"""Installed-wheel tests for the four Tokenless lifecycle SDK operations."""

from __future__ import annotations

import contextlib
import csv
import gc
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import fields
from pathlib import Path
from unittest.mock import Mock, patch

from anolisa_tokenless import (
    AppliedOperation,
    Attribution,
    BeforeModelCapabilities,
    BeforeModelRequest,
    ContentOrigin,
    ContentType,
    DomainRolloutMode,
    OutputOptimization,
    PostToolCapabilities,
    PostToolReplacementCapability,
    PostToolRequest,
    PreToolAction,
    PreToolCapabilities,
    PreToolRequest,
    RecoveryMethod,
    ResultKind,
    RetrieveRequest,
    RtkRolloutConfig,
    TokenlessConfig,
    TokenlessError,
    TokenlessSdk,
    ToolResultStatus,
)
from anolisa_tokenless.sdk import _kill_process_tree

SDK_LOGGER = "anolisa_tokenless.sdk"
REQUIRES_POSIX_STUBS = unittest.skipIf(sys.platform == "win32", "uses POSIX shell stubs")


def wait_until_gone(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        # A killed descendant stays a zombie until PID 1 reaps it.
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            state = ""
        if state == "Z":
            return True
        time.sleep(0.05)
    return False


class TokenlessSdkTests(unittest.IsolatedAsyncioTestCase):
    """Exercise all four lifecycle boundaries against the native runtime."""

    def test_recovery_method_wire_and_validation(self) -> None:
        self.assertEqual(RecoveryMethod().as_dict(), {"kind": "none"})
        self.assertEqual(RecoveryMethod.shell().as_dict(), {"kind": "shell"})
        self.assertEqual(
            RecoveryMethod.tool("tenant-retrieve_2").as_dict(),
            {"kind": "tool", "name": "tenant-retrieve_2"},
        )
        for name in ("", "x" * 65, "tool name", "tool\nname", "工具", "tool;command"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                RecoveryMethod.tool(name)
        for kind, name in (
            ("unknown", None),
            ("shell", "unexpected"),
            ("none", "unexpected"),
            ("tool", None),
        ):
            with self.subTest(kind=kind, name=name), self.assertRaises(ValueError):
                RecoveryMethod(kind, name)

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(prefix="tokenless-sdk-test-")
        self.attribution = Attribution("sdk-test", "session-a")

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def sdk(self, **overrides: object) -> TokenlessSdk:
        return TokenlessSdk(
            TokenlessConfig(
                data_dir=Path(self.temporary_directory.name),
                **overrides,
            )
        )

    def pre_tool_request(self, command: str = "grep needle file.txt") -> PreToolRequest:
        return PreToolRequest(
            tool_name="shell",
            arguments={"command": command, "other": [1]},
            command_field="command",
            capabilities=PreToolCapabilities(replace_arguments=True, block_and_suggest=False),
            attribution=Attribution("sdk-agent", "sdk-session", "call-7"),
        )

    def stub_launcher(self, body: str) -> Path:
        stub = Path(self.temporary_directory.name) / "stub-tokenless"
        stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
        return stub

    def test_record_reduction_operation_uses_the_core_wire_value(self) -> None:
        self.assertEqual(AppliedOperation("tabular_compaction"), AppliedOperation.TABULAR_COMPACTION)
        self.assertEqual(
            AppliedOperation("tabular_row_reduction"), AppliedOperation.TABULAR_ROW_REDUCTION
        )
        self.assertEqual(
            AppliedOperation("json_record_reduction"),
            AppliedOperation.JSON_RECORD_REDUCTION,
        )
        self.assertEqual(
            AppliedOperation("terminal_cleanup"),
            AppliedOperation.TERMINAL_CLEANUP,
        )
        self.assertEqual(
            AppliedOperation("build_log_reduction"),
            AppliedOperation.BUILD_LOG_REDUCTION,
        )
        self.assertEqual(
            AppliedOperation("browser_snapshot_reduction"),
            AppliedOperation.BROWSER_SNAPSHOT_REDUCTION,
        )
        self.assertEqual(
            AppliedOperation("vcs_status_reduction"),
            AppliedOperation.VCS_STATUS_REDUCTION,
        )
        self.assertEqual(ContentType("browser_snapshot"), ContentType.BROWSER_SNAPSHOT)
        self.assertEqual(ContentType("vcs_status"), ContentType.VCS_STATUS)
        with self.assertRaises(ValueError):
            AppliedOperation("unknown_operation")

    async def test_before_model_compresses_schema_and_scopes_retrieve(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        description = "SCHEMA_SENTINEL " + "details " * 500
        tool = {
            "type": "function",
            "function": {
                "name": "lookup",
                "description": description,
                "parameters": {"type": "object", "properties": {}},
            },
        }
        request = BeforeModelRequest(
            tools=(tool, {"type": "web_search"}),
            visible_context="",
            capabilities=BeforeModelCapabilities(
                replace_tools=True,
                recovery=RecoveryMethod.tool("tokenless_retrieve"),
            ),
            attribution=self.attribution,
        )
        result = await sdk.before_model(request)

        self.assertEqual(tool["function"]["description"], description)
        self.assertEqual(result.tools[1], {"type": "web_search"})
        marker = re.search(
            r"If needed, call tool tokenless_retrieve with hash_or_marker=([0-9a-f]{24})",
            result.tools[0]["function"]["description"],
        )
        self.assertIsNotNone(marker)
        assert marker is not None
        self.assertIn(marker.group(1), result.visible_markers)

        recovered = await sdk.retrieve(
            RetrieveRequest(
                marker.group(1).upper(),
                result.visible_markers,
                self.attribution,
            )
        )
        self.assertEqual(recovered.payload, description)
        with self.assertRaisesRegex(TokenlessError, "not authorized"):
            await sdk.retrieve(RetrieveRequest(marker.group(1), frozenset(), self.attribution))

    async def test_html_extraction_is_on_by_default_and_recovers_the_page(self) -> None:
        original = (
            "<!DOCTYPE html><html><head><title>Guide</title></head><body>"
            "<nav><a href='/'>Home</a></nav><main><h1>Guide</h1>"
            + "".join(f"<p>Section {i}: {'explanatory prose ' * 10}</p>" for i in range(8))
            + "</main><footer>footer</footer><script>" + "window.x = 1;" * 40 + "</script>"
            "</body></html>"
        )
        default_sdk = self.sdk(rtk_enabled=False)
        disabled_sdk = self.sdk(rtk_enabled=False, html_extraction_enabled=False)
        for sdk, origin, command, applied in (
            (disabled_sdk, ContentOrigin.COMMAND_OUTPUT, None, False),
            (default_sdk, ContentOrigin.COMMAND_OUTPUT, None, True),
            (default_sdk, ContentOrigin.COMMAND_OUTPUT, "cat page.html", False),
            (default_sdk, ContentOrigin.COMMAND_OUTPUT, "cat page.html | head -c 9000", True),
            (default_sdk, ContentOrigin.API_RESPONSE, "cat page.html", True),
            (default_sdk, ContentOrigin.FILE_CONTENT, None, False),
            (default_sdk, ContentOrigin.FILE_READ, None, False),
        ):
            with self.subTest(
                enabled=sdk.config.html_extraction_enabled, origin=origin, command=command
            ):
                attribution = Attribution("sdk-agent", "sdk-session", "html-1")
                result = await sdk.post_tool(
                    PostToolRequest(
                        result_kind=ResultKind.TOOL,
                        tool_name="Bash",
                        content=original,
                        status=ToolResultStatus.SUCCESS,
                        content_origin=origin,
                        output_optimization=OutputOptimization.NONE,
                        capabilities=PostToolCapabilities(
                            True, RecoveryMethod.tool("tokenless_retrieve"), True
                        ),
                        attribution=attribution,
                        command=command,
                    )
                )
                self.assertEqual(result.content_type, ContentType.HTML)
                if not applied:
                    self.assertEqual(result.applied_operations, ())
                    self.assertEqual(result.output, original)
                    continue
                self.assertEqual(result.applied_operations, (AppliedOperation.HTML_EXTRACTION,))
                self.assertEqual(result.recoverability.value, "retrievable")
                self.assertLess(len(result.output), len(original))
                self.assertIn("Title: Guide\n# Guide\n\nSection 0: explanatory prose", result.output)
                self.assertNotIn("Home", result.output)
                self.assertEqual(len(result.stash_keys), 1)
                retrieved = await sdk.retrieve(
                    RetrieveRequest(result.stash_keys[0], frozenset(result.stash_keys), attribution)
                )
                self.assertEqual(retrieved.payload, original)

    def test_config_contains_runtime_resources_and_search_control(self) -> None:
        with self.assertRaisesRegex(ValueError, "absolute path"):
            TokenlessConfig(data_dir="relative")
        self.assertEqual(
            {field.name for field in fields(TokenlessConfig)},
            {
                "data_dir",
                "retrieve_tool_name",
                "rtk_enabled",
                "search_path_sharing_enabled",
                "diff_compression_enabled",
                "mixed_content_enabled",
                "html_extraction_enabled",
                "compression_enabled",
                "browser_snapshot_enabled",
                "vcs_status_enabled",
                "vcs_log_enabled",
                "embedded_content_enabled",
                "rtk_rollout",
                "exclude_commands",
            },
        )

    def test_legacy_positional_config_preserves_disabled_compression(self) -> None:
        for mixed_enabled in (False, True):
            with self.subTest(mixed_enabled=mixed_enabled), patch.dict(
                os.environ,
                {
                    "TOKENLESS_COMPRESSION_ENABLED": "1",
                    "TOKENLESS_HTML_EXTRACTION_ENABLED": "1",
                    "TOKENLESS_MIXED_CONTENT_ENABLED": "1" if mixed_enabled else "0",
                },
            ):
                config = TokenlessConfig(
                    None, "tokenless_retrieve", True, True, True, False, False
                )
                self.assertFalse(config.compression_enabled)
                self.assertFalse(config.html_extraction_enabled)
                self.assertTrue(config.diff_compression_enabled)
                self.assertEqual(config.mixed_content_enabled, mixed_enabled)

    def test_boolean_environment_values_trim_whitespace(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TOKENLESS_COMPRESSION_ENABLED": " \t\n",
                "TOKENLESS_DIFF_COMPRESSION_ENABLED": "  FaLsE  ",
                "TOKENLESS_MIXED_CONTENT_ENABLED": "\tYeS ",
                "TOKENLESS_EMBEDDED_CONTENT_ENABLED": "  0  ",
            },
        ):
            config = self.sdk(rtk_enabled=False).config
        self.assertTrue(config.compression_enabled)
        self.assertFalse(config.diff_compression_enabled)
        self.assertTrue(config.mixed_content_enabled)
        self.assertFalse(config.embedded_content_enabled)

    def test_legacy_positional_config_preserves_rollout_and_exclude_commands(self) -> None:
        rollout = RtkRolloutConfig()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENLESS_VCS_STATUS_ENABLED", None)
            os.environ.pop("TOKENLESS_VCS_LOG_ENABLED", None)
            os.environ.pop("TOKENLESS_EMBEDDED_CONTENT_ENABLED", None)
            config = TokenlessConfig(
                None,
                "tokenless_retrieve",
                False,
                True,
                True,
                True,
                True,
                False,
                True,
                rollout,
                ("custom-cli",),
            )
            config_with_vcs = TokenlessConfig(
                None,
                "tokenless_retrieve",
                False,
                True,
                True,
                True,
                True,
                False,
                True,
                rollout,
                ("custom-cli",),
                False,
                False,
            )
        self.assertIs(config.rtk_rollout, rollout)
        self.assertEqual(config.exclude_commands, ("custom-cli",))
        self.assertTrue(config.vcs_status_enabled)
        self.assertTrue(config.vcs_log_enabled)
        self.assertTrue(config.embedded_content_enabled)
        self.assertIs(config_with_vcs.rtk_rollout, rollout)
        self.assertEqual(config_with_vcs.exclude_commands, ("custom-cli",))
        self.assertFalse(config_with_vcs.vcs_status_enabled)
        self.assertFalse(config_with_vcs.vcs_log_enabled)
        self.assertTrue(config_with_vcs.embedded_content_enabled)

    async def test_environment_controls_sdk_candidates_and_explicit_overrides(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TOKENLESS_COMPRESSION_ENABLED": "0",
                "TOKENLESS_SEARCH_PATH_SHARING_ENABLED": "false",
                "TOKENLESS_DIFF_COMPRESSION_ENABLED": "yes",
                "TOKENLESS_HTML_EXTRACTION_ENABLED": "0",
                "TOKENLESS_VCS_STATUS_ENABLED": "0",
                "TOKENLESS_VCS_LOG_ENABLED": "0",
                "TOKENLESS_EMBEDDED_CONTENT_ENABLED": "false",
            },
        ):
            sdk = self.sdk(rtk_enabled=False)
            active = self.sdk(
                rtk_enabled=False,
                compression_enabled=True,
                vcs_status_enabled=True,
                vcs_log_enabled=True,
            )
        self.assertFalse(sdk.config.search_path_sharing_enabled)
        self.assertTrue(sdk.config.diff_compression_enabled)
        self.assertFalse(sdk.config.html_extraction_enabled)
        self.assertFalse(sdk.config.vcs_status_enabled)
        self.assertTrue(active.config.vcs_status_enabled)
        self.assertFalse(sdk.config.vcs_log_enabled)
        self.assertTrue(active.config.vcs_log_enabled)
        self.assertFalse(sdk.config.embedded_content_enabled)
        content = json.dumps([{"id": i, "name": "record " * 20} for i in range(10)], indent=4)
        request = PostToolRequest(
            result_kind=ResultKind.TOOL,
            tool_name="api_call",
            content=content,
            status=ToolResultStatus.SUCCESS,
            content_origin=ContentOrigin.API_RESPONSE,
            output_optimization=OutputOptimization.NONE,
            capabilities=PostToolCapabilities(
                replace_output=True,
                replace_with_text=True,
                recovery=RecoveryMethod(),
            ),
            attribution=Attribution("test-agent", "env-session", "env-tool-call"),
        )
        dry_run = await sdk.post_tool(request)
        self.assertEqual(dry_run.disposition.value, "dry_run")
        self.assertEqual(dry_run.output, content)
        applied = await active.post_tool(request)
        self.assertEqual(applied.disposition.value, "applied")
        self.assertLess(len(applied.output), len(content))

    def test_config_identifies_invalid_retrieve_tool_names(self) -> None:
        for name in ("", "x" * 65, "tool.name", "tool:name", "tool name", "工具"):
            with self.subTest(name=name), self.assertRaisesRegex(
                ValueError, r"^retrieve_tool_name: recovery tool name"
            ):
                TokenlessConfig(retrieve_tool_name=name)
        self.assertEqual(
            TokenlessConfig(retrieve_tool_name="tenant-retrieve_2").retrieve_tool_name,
            "tenant-retrieve_2",
        )

    async def test_vcs_status_is_lossless_and_kill_switch_gates_wire_values(self) -> None:
        status_output = (
            "On branch main\n"
            "Your branch is ahead of 'origin/main' by 1 commit.\n"
            '  (use "git push" to publish your local commits)\n\n'
            "Changes not staged for commit:\n"
            '  (use "git add <file>..." to update what will be committed)\n'
            '  (use "git restore <file>..." to discard changes in working directory)\n'
            "\tmodified:   crates/tokenless-runtime/src/entry.rs\n"
            "\tmodified:   crates/tokenless-runtime/src/lib.rs\n"
            "\tmodified:   crates/tokenless-runtime/src/tests.rs\n\n"
            'no changes added to commit (use "git add" and/or "git commit -a")\n'
        )
        request = PostToolRequest(
            result_kind=ResultKind.TOOL,
            tool_name="Bash",
            content=status_output,
            status=ToolResultStatus.SUCCESS,
            content_origin=ContentOrigin.COMMAND_OUTPUT,
            output_optimization=OutputOptimization.NONE,
            capabilities=PostToolCapabilities(
                replace_output=True,
                replace_with_text=True,
                recovery=RecoveryMethod(),
            ),
            attribution=Attribution("test-agent", "vcs-status-session", "vcs-status-call"),
            command="git status",
        )
        enabled_sdk = self.sdk(rtk_enabled=False)
        disabled_sdk = self.sdk(rtk_enabled=False, vcs_status_enabled=False)

        applied = await enabled_sdk.post_tool(request)
        self.assertEqual(applied.disposition.value, "applied")
        self.assertEqual(applied.content_type, ContentType.VCS_STATUS)
        self.assertEqual(applied.applied_operations, (AppliedOperation.VCS_STATUS_REDUCTION,))
        self.assertEqual(applied.recoverability.value, "lossless")
        self.assertEqual(applied.stash_keys, ())
        self.assertIn("M crates/tokenless-runtime/src/{entry.rs,lib.rs,tests.rs}", applied.output)

        gated = await disabled_sdk.post_tool(request)
        self.assertEqual(gated.disposition.value, "passthrough")
        self.assertEqual(gated.content_type, ContentType.PLAIN_TEXT)
        self.assertEqual(gated.applied_operations, ())
        self.assertEqual(gated.output, status_output)

    async def test_vcs_log_stages_and_kill_switch_gate_wire_values(self) -> None:
        log_output = "\n".join(
            f"commit {i:040x}\n"
            "Author: Alice Developer <alice@example.com>\n"
            f"Date:   Tue Dec {1 + (i % 20)} 14:51:40 2026 +0800\n\n"
            f"    feat(tokenless): commit summary {i}\n"
            "    \n"
            "    Detailed body paragraph that explains the commit invariants and\n"
            "    verifies that lossless fallback preserves full commit metadata.\n"
            "    Additional context ensures the fixture exceeds the Stage 2 token floor\n"
            "    and yields net savings well above the Stage 2 minimum threshold.\n"
            "    Signed-off-by: Alice Developer <alice@example.com>\n\n"
            " crates/tokenless-compressors/src/vcs/log.rs | 40 +++++++++---\n"
            " 1 file changed, 30 insertions(+), 10 deletions(-)\n"
            for i in range(16)
        )
        lossless_request = PostToolRequest(
            result_kind=ResultKind.TOOL,
            tool_name="Bash",
            content=log_output,
            status=ToolResultStatus.SUCCESS,
            content_origin=ContentOrigin.COMMAND_OUTPUT,
            output_optimization=OutputOptimization.NONE,
            capabilities=PostToolCapabilities(
                replace_output=True,
                replace_with_text=True,
                recovery=RecoveryMethod(),
            ),
            attribution=Attribution("test-agent", "vcs-log-session", "vcs-log-call-s1"),
            command="git log -n 16 --stat",
        )
        request = PostToolRequest(
            result_kind=ResultKind.TOOL,
            tool_name="Bash",
            content=log_output,
            status=ToolResultStatus.SUCCESS,
            content_origin=ContentOrigin.COMMAND_OUTPUT,
            output_optimization=OutputOptimization.NONE,
            capabilities=PostToolCapabilities(
                replace_output=True,
                replace_with_text=True,
                recovery=RecoveryMethod.shell(),
            ),
            attribution=Attribution("test-agent", "vcs-log-session", "vcs-log-call"),
            command="git log -n 16 --stat",
        )
        enabled_sdk = self.sdk(rtk_enabled=False)
        disabled_sdk = self.sdk(rtk_enabled=False, vcs_log_enabled=False)

        stage1 = await enabled_sdk.post_tool(lossless_request)
        self.assertEqual(stage1.disposition.value, "applied")
        self.assertEqual(stage1.content_type, ContentType.VCS_LOG)
        self.assertEqual(stage1.applied_operations, (AppliedOperation.VCS_LOG_REDUCTION,))
        self.assertEqual(stage1.recoverability.value, "lossless")
        self.assertEqual(stage1.stash_keys, ())

        applied = await enabled_sdk.post_tool(request)
        self.assertEqual(applied.disposition.value, "applied")
        self.assertEqual(applied.content_type, ContentType.VCS_LOG)
        self.assertEqual(applied.applied_operations, (AppliedOperation.VCS_LOG_REDUCTION,))
        self.assertEqual(applied.recoverability.value, "retrievable")
        self.assertEqual(len(applied.stash_keys), 1)
        self.assertIn("0000000000000000000000000000000000000000", applied.output)
        self.assertIn("crates/tokenless-compressors/src/vcs/log.rs (40)", applied.output)

        gated = await disabled_sdk.post_tool(request)
        self.assertEqual(gated.disposition.value, "passthrough")
        self.assertEqual(gated.content_type, ContentType.PLAIN_TEXT)
        self.assertEqual(gated.applied_operations, ())
        self.assertEqual(gated.output, log_output)

    async def test_mixed_content_environment_default_and_explicit_override(self) -> None:
        body = json.dumps([{"id": i, "name": "record " * 20} for i in range(10)], indent=4)
        content = f"before\n{body}\nafter\n"
        request = PostToolRequest(
            result_kind=ResultKind.TOOL,
            tool_name="api_call",
            content=content,
            status=ToolResultStatus.SUCCESS,
            content_origin=ContentOrigin.API_RESPONSE,
            output_optimization=OutputOptimization.NONE,
            capabilities=PostToolCapabilities(
                replace_output=True,
                replace_with_text=True,
                recovery=RecoveryMethod(),
            ),
            attribution=Attribution("test-agent", "mixed-session", "mixed-tool-call"),
        )
        for env_value, override, enabled in [
            ("", None, False),
            ("0", None, False),
            ("TRUE", None, True),
            ("yes", None, True),
            ("1", False, False),
            ("0", True, True),
        ]:
            with self.subTest(env_value=env_value, override=override):
                options = {} if override is None else {"mixed_content_enabled": override}
                with patch.dict(os.environ, {"TOKENLESS_MIXED_CONTENT_ENABLED": env_value}):
                    sdk = self.sdk(rtk_enabled=False, compression_enabled=True, **options)
                self.assertEqual(sdk.config.mixed_content_enabled, enabled)
                result = await sdk.post_tool(request)
                if enabled:
                    self.assertEqual(result.disposition.value, "applied")
                    self.assertTrue(result.output.startswith("before\n"))
                    self.assertTrue(result.output.endswith("\nafter\n"))
                    self.assertLess(len(result.output), len(content))
                else:
                    self.assertEqual(result.disposition.value, "passthrough")
                    self.assertEqual(result.output, content)

    def test_packaged_launcher_requires_a_stable_filesystem_resource(self) -> None:
        with patch("anolisa_tokenless.sdk.files") as package_files:
            package_files.return_value.joinpath.return_value = object()
            with self.assertRaisesRegex(RuntimeError, "unpacked wheel"):
                self.sdk()

    def test_packaged_launcher_uses_the_platform_executable_name(self) -> None:
        package = Path(self.temporary_directory.name) / "package"
        (package / "_bin").mkdir(parents=True)
        for platform, name in (
            ("win32", "tokenless.exe"),
            ("linux", "tokenless"),
            ("darwin", "tokenless"),
        ):
            with self.subTest(platform=platform):
                executable = package / "_bin" / name
                executable.touch(mode=0o755)
                with patch("sys.platform", platform), patch(
                    "anolisa_tokenless.sdk.files", return_value=package
                ):
                    self.assertEqual(self.sdk()._rtk_launcher, executable)
                executable.unlink()

    async def test_pre_tool_uses_core_rewrite_and_preserves_input(self) -> None:
        sdk = self.sdk()
        original_arguments = {"command": "git status", "other": [1]}
        result = await sdk.pre_tool(
            PreToolRequest(
                tool_name="shell",
                arguments=original_arguments,
                command_field="command",
                capabilities=PreToolCapabilities(
                    replace_arguments=True,
                    block_and_suggest=False,
                ),
                attribution=Attribution("sdk-agent", "sdk-session", "call-7"),
            )
        )
        self.assertEqual(result.action, PreToolAction.REPLACE_ARGUMENTS)
        self.assertEqual(result.output_optimization, OutputOptimization.RTK)
        self.assertEqual(original_arguments["command"], "git status")
        # The CLI names itself by its resolved path.
        launcher = os.path.realpath(sdk._rtk_launcher)
        self.assertIn(f"{launcher} rtk git status", result.arguments["command"])
        self.assertIn("TOKENLESS_AGENT_ID=sdk-agent", result.arguments["command"])
        self.assertIn("TOKENLESS_SESSION_ID=sdk-session", result.arguments["command"])
        self.assertIn("TOKENLESS_TOOL_USE_ID=call-7", result.arguments["command"])
        self.assertIn(
            f"TOKENLESS_DATA_DIR={self.temporary_directory.name}",
            result.arguments["command"],
        )

    async def test_pre_tool_leaves_search_commands_for_post_tool(self) -> None:
        sdk = self.sdk()
        for command in ("grep needle file.txt", "rg 'foo|bar' src"):
            with self.subTest(command=command):
                request = self.pre_tool_request(command)
                result = await sdk.pre_tool(request)
                self.assertEqual(result.action, PreToolAction.PASSTHROUGH)
                self.assertEqual(result.output_optimization, OutputOptimization.NONE)
                self.assertEqual(request.arguments, {"command": command, "other": [1]})
                self.assertEqual(result.arguments, request.arguments)

    async def test_pre_tool_leaves_build_log_commands_for_post_tool(self) -> None:
        sdk = self.sdk()
        original_arguments = {"command": "cargo test --workspace", "timeout": 120}
        result = await sdk.pre_tool(
            PreToolRequest(
                tool_name="shell",
                arguments=original_arguments,
                command_field="command",
                capabilities=PreToolCapabilities(
                    replace_arguments=True,
                    block_and_suggest=False,
                ),
                attribution=Attribution("sdk-agent", "sdk-session", "call-build"),
            )
        )
        self.assertEqual(result.action, PreToolAction.PASSTHROUGH)
        self.assertEqual(result.output_optimization, OutputOptimization.NONE)
        self.assertEqual(result.arguments, original_arguments)

    @REQUIRES_POSIX_STUBS
    async def test_pre_tool_timeout_kills_the_process_tree_and_passes_through(self) -> None:
        sdk = self.sdk()
        pids = Path(self.temporary_directory.name) / "pids"
        # The background sleep keeps stdout open, as a stalled `git` would.
        sdk._rtk_launcher = self.stub_launcher(f'sleep 60 &\necho "$! $$" > "{pids}"\nwait')
        request = self.pre_tool_request()
        started = time.monotonic()
        with (
            patch("anolisa_tokenless.sdk._PRE_TOOL_TIMEOUT_SECONDS", 1.0),
            self.assertLogs(SDK_LOGGER, "WARNING") as logs,
        ):
            result = await sdk.pre_tool(request)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("exceeded", logs.output[0])
        self.assertEqual(result.action, PreToolAction.PASSTHROUGH)
        self.assertEqual(result.output_optimization, OutputOptimization.NONE)
        self.assertEqual(result.arguments, request.arguments)
        for pid in pids.read_text(encoding="utf-8").split():
            self.assertTrue(wait_until_gone(int(pid)), pid)

    @REQUIRES_POSIX_STUBS
    async def test_pre_tool_failures_pass_through_and_warn_once(self) -> None:
        missing = Path(self.temporary_directory.name) / "missing"
        action = 'result":{"arguments":{},"action":"unknown","output_optimization":"none"}'
        for name, body, detail in (
            ("missing launcher", None, "cannot start"),
            ("exit status", "echo boom >&2\nexit 1", "boom"),
            ("killed", "kill -9 $$", "exited with -9"),
            ("not JSON", "cat >/dev/null\necho not-json", "malformed"),
            ("no result", "cat >/dev/null\necho '{}'", "malformed"),
            ("unknown action", f"cat >/dev/null\necho '{{\"{action}}}'", "malformed"),
        ):
            with self.subTest(name):
                sdk = self.sdk()
                sdk._rtk_launcher = missing if body is None else self.stub_launcher(body)
                request = self.pre_tool_request()
                with self.assertLogs(SDK_LOGGER, "WARNING") as logs:
                    result = await sdk.pre_tool(request)
                self.assertIn(detail, logs.output[0])
                self.assertEqual(result.action, PreToolAction.PASSTHROUGH)
                self.assertEqual(result.output_optimization, OutputOptimization.NONE)
                self.assertEqual(result.arguments, request.arguments)
                self.assertIsNot(result.arguments, request.arguments)
                with self.assertNoLogs(SDK_LOGGER, "WARNING"):
                    await sdk.pre_tool(request)

    @REQUIRES_POSIX_STUBS
    async def test_pre_tool_rejects_envelopes_from_another_contract(self) -> None:
        result = (
            '"result":{"arguments":{"command":"changed"},'
            '"action":"replace_arguments","output_optimization":"rtk"}'
        )
        envelopes = {
            "legacy protocol": '{"protocol_version":1,"operation":"pre_tool",' + result + "}",
            "other operation": '{"protocol_version":2,"operation":"post_tool",' + result + "}",
            "missing version": '{"operation":"pre_tool",' + result + "}",
        }
        for name, envelope in envelopes.items():
            with self.subTest(name):
                sdk = self.sdk()
                sdk._rtk_launcher = self.stub_launcher(
                    f"cat >/dev/null\necho '{envelope}'"
                )
                request = self.pre_tool_request()
                with self.assertLogs(SDK_LOGGER, "WARNING") as logs:
                    output = await sdk.pre_tool(request)
                self.assertIn("malformed", logs.output[0])
                self.assertEqual(output.action, PreToolAction.PASSTHROUGH)
                self.assertEqual(output.output_optimization, OutputOptimization.NONE)
                self.assertEqual(output.arguments, request.arguments)
                self.assertIsNot(output.arguments, request.arguments)

        tagged = '{"protocol_version":2,"operation":"pre_tool",' + result + "}"
        sdk = self.sdk()
        sdk._rtk_launcher = self.stub_launcher(f"cat >/dev/null\necho '{tagged}'")
        output = await sdk.pre_tool(self.pre_tool_request())
        self.assertEqual(output.action, PreToolAction.REPLACE_ARGUMENTS)
        self.assertEqual(output.output_optimization, OutputOptimization.RTK)
        self.assertEqual(output.arguments, {"command": "changed"})

    async def test_pre_tool_raises_for_a_request_the_cli_cannot_decode(self) -> None:
        request = PreToolRequest(
            tool_name=1,  # type: ignore[arg-type]
            arguments={"command": "grep needle file.txt"},
            command_field="command",
            capabilities=PreToolCapabilities(replace_arguments=True, block_and_suggest=False),
            attribution=Attribution("sdk-agent", "sdk-session", "call-7"),
        )
        with self.assertRaisesRegex(ValueError, "invalid PreTool request"):
            await self.sdk().pre_tool(request)

    async def test_pre_tool_applies_a_newly_trusted_filter_on_the_next_call(self) -> None:
        root = Path(self.temporary_directory.name)
        project = root / "project"
        (project / ".rtk").mkdir(parents=True)
        (project / ".rtk" / "filters.toml").write_text(
            'schema_version = 1\n[filters.review]\nmatch_command = "^reviewtool "\n'
            "max_lines = 5\n",
            encoding="utf-8",
        )
        sdk = self.sdk()
        request = self.pre_tool_request("reviewtool list")
        with (
            contextlib.chdir(project),
            patch.dict(
                os.environ,
                {
                    "HOME": str(root / "home"),
                    "XDG_CONFIG_HOME": str(root / "config"),
                    "XDG_DATA_HOME": str(root / "data"),
                },
            ),
        ):
            untrusted = await sdk.pre_tool(request)
            subprocess.run(
                [sdk._rtk_launcher, "rtk", "trust", "--yes"], check=True, capture_output=True
            )
            trusted = await sdk.pre_tool(request)
        self.assertEqual(untrusted.action, PreToolAction.PASSTHROUGH)
        self.assertEqual(trusted.action, PreToolAction.REPLACE_ARGUMENTS)
        self.assertIn("rtk reviewtool list", trusted.arguments["command"])

    @REQUIRES_POSIX_STUBS
    async def test_pre_tool_keeps_child_diagnostics_off_the_host_stderr(self) -> None:
        response = (
            '{"protocol_version":2,"operation":"pre_tool","result":'
            '{"arguments":{"command":"x"},"action":"passthrough",'
            '"output_optimization":"none"}}'
        )
        child_diagnostic = "pre-tool fixture child diagnostic"
        sdk = self.sdk()
        sdk._rtk_launcher = self.stub_launcher(
            f"cat >/dev/null\necho '{child_diagnostic}' >&2\necho '{response}'"
        )
        with tempfile.TemporaryFile() as captured:
            host_stderr = os.dup(2)
            os.dup2(captured.fileno(), 2)
            try:
                result = await sdk.pre_tool(self.pre_tool_request())
            finally:
                os.dup2(host_stderr, 2)
                os.close(host_stderr)
            captured.seek(0)
            # Host logs such as asyncio slow-task warnings can also reach fd 2.
            self.assertNotIn(child_diagnostic.encode(), captured.read())
        self.assertEqual(result.arguments, {"command": "x"})

    def test_timeout_kills_the_windows_tree_with_taskkill(self) -> None:
        process = Mock(pid=42)
        with (
            patch("sys.platform", "win32"),
            patch("subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
            patch.dict(os.environ, {"SystemRoot": "C:\\Windows"}),
            patch("subprocess.run") as run,
        ):
            _kill_process_tree(process)
        command = run.call_args.args[0]
        self.assertTrue(command[0].endswith("taskkill.exe"), command)
        self.assertEqual(command[1:], ["/T", "/F", "/PID", "42"])
        process.kill.assert_not_called()
        process.wait.assert_called_once()
        # Reader threads may still hold the pipes on Windows.
        process.stdout.close.assert_not_called()

    def test_timeout_falls_back_to_the_child_when_the_tree_kill_fails(self) -> None:
        for platform, kill, patched in (
            ("win32", "subprocess.run", subprocess.TimeoutExpired("taskkill", 1)),
            ("linux", "os.killpg", PermissionError()),
        ):
            with self.subTest(platform):
                process = Mock(pid=42)
                process.wait.side_effect = subprocess.TimeoutExpired("tokenless", 1)
                with (
                    patch("sys.platform", platform),
                    patch("subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
                    patch(kill, side_effect=patched),
                ):
                    _kill_process_tree(process)
                process.kill.assert_called_once()

    def test_post_tool_tool_kind_requires_call_identity_for_wire_strings(self) -> None:
        with self.assertRaisesRegex(ValueError, "tool_use_id"):
            PostToolRequest(
                result_kind="tool",  # type: ignore[arg-type]
                tool_name="api",
                content="result",
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.API_RESPONSE,
                output_optimization=OutputOptimization.NONE,
                capabilities=PostToolCapabilities(True, RecoveryMethod.shell(), True),
                attribution=self.attribution,
            )

    async def test_post_tool_routes_rtk_error_and_retrieve_in_core(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        capabilities = PostToolCapabilities(
            replace_output=True,
            recovery=RecoveryMethod.tool("tokenless_retrieve"),
            replace_with_text=True,
        )
        attribution = Attribution("sdk-agent", "sdk-session", "call-8")

        optimized_content = json.dumps({"items": list(range(100))})
        optimized = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="shell",
                content=optimized_content,
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.COMMAND_OUTPUT,
                output_optimization=OutputOptimization.RTK,
                capabilities=capabilities,
                attribution=attribution,
            )
        )
        self.assertEqual(optimized.output, optimized_content)
        self.assertEqual(optimized.applied_operations, ())

        error = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="shell",
                content="/bin/sh: jq: command not found",
                status=ToolResultStatus.ERROR,
                content_origin=ContentOrigin.COMMAND_OUTPUT,
                output_optimization=OutputOptimization.NONE,
                capabilities=capabilities,
                attribution=attribution,
            )
        )
        self.assertEqual(error.disposition.value, "tool_error")
        self.assertEqual(error.output, "/bin/sh: jq: command not found")
        self.assertIsNone(error.additional_context)

        retrieved = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.RETRIEVE,
                tool_name="tokenless_retrieve",
                content="restored payload",
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.API_RESPONSE,
                output_optimization=OutputOptimization.NONE,
                capabilities=capabilities,
                attribution=self.attribution,
            )
        )
        self.assertEqual(retrieved.output, "restored payload")
        self.assertEqual(retrieved.applied_operations, ())

    async def test_post_tool_uses_core_json_pipeline(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        records = [{"name": "same", "value": index, "message": "x" * 80} for index in range(300)]
        original = json.dumps(
            {"items": records},
            separators=(",", ":"),
        )
        result = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="api",
                content=original,
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.API_RESPONSE,
                output_optimization=OutputOptimization.NONE,
                capabilities=PostToolCapabilities(
                    replace_output=True,
                    recovery=RecoveryMethod.tool("tokenless_retrieve"),
                    replace_with_text=False,
                ),
                attribution=Attribution("sdk-agent", "sdk-session", "call-9"),
            )
        )
        self.assertLess(len(result.output.encode()), len(original.encode()))
        self.assertIn(
            AppliedOperation.JSON_RECORD_REDUCTION,
            result.applied_operations,
        )
        self.assertEqual(result.recoverability.value, "retrievable")
        self.assertEqual(len(result.stash_keys), 1)

        restored = await sdk.retrieve(
            RetrieveRequest(
                result.stash_keys[0],
                frozenset(result.stash_keys),
                Attribution("sdk-agent", "sdk-session", "call-9"),
            )
        )
        self.assertEqual(json.loads(restored.payload), records)

    async def test_pnpm_layout_compaction_preserves_dependency_rows_without_recovery(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        # Synthetic dependency list: repeated rows and removals must retain their order.
        rows = [
            ("+", "@types/node", "25.9.9", "26.6.6"),
            ("+", "typescript", "5.9.3", "7.0.2"),
            ("-", "vitest", "3.2.7", "5.1.0"),
            ("+", "typescript", "5.9.3", "7.0.2"),
            ("+", "esbuild", "0.28.2", None),
        ]
        original = "devDependencies:\n" + "".join(
            f"{sign} {name} {version}"
            + (f" ({available} is available)" if available else "")
            + "\n"
            for sign, name, version, available in rows
        ) + "\nDone in 13.8s using pnpm v10.33.4\n"
        result = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="shell",
                content=original,
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.COMMAND_OUTPUT,
                output_optimization=OutputOptimization.NONE,
                capabilities=PostToolCapabilities(True, RecoveryMethod(), True),
                attribution=Attribution("sdk-agent", "sdk-session", "pnpm-layout"),
            )
        )
        self.assertEqual(result.disposition.value, "applied")
        self.assertEqual(result.content_type, ContentType.BUILD_LOG)
        self.assertEqual(result.applied_operations, (AppliedOperation.BUILD_LOG_REDUCTION,))
        self.assertEqual(result.recoverability.value, "lossless")
        self.assertEqual(result.stash_keys, ())
        self.assertLess(len(result.output), len(original))
        self.assertLess(result.after_tokens, result.before_tokens)
        self.assertEqual(
            result.output,
            "devDependencies (version; available):\n" + "".join(
                f"{sign} {name} {version}" + (f"; {available}" if available else "") + "\n"
                for sign, name, version, available in rows
            ) + "\nDone in 13.8s using pnpm v10.33.4\n",
        )

    async def test_post_tool_rejects_unknown_applied_operations(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        request = PostToolRequest(
            result_kind=ResultKind.TOOL,
            tool_name="shell",
            content="original output",
            status=ToolResultStatus.SUCCESS,
            content_origin=ContentOrigin.COMMAND_OUTPUT,
            output_optimization=OutputOptimization.NONE,
            capabilities=PostToolCapabilities(True, RecoveryMethod(), True),
            attribution=Attribution("sdk-agent", "sdk-session", "unknown-operation"),
        )
        with patch.object(sdk, "runtime") as runtime:
            runtime._post_tool_json.return_value = json.dumps({
                "output": "compact",
                "disposition": "applied",
                "content_type": "build_log",
                "applied_operations": ["build_log_reduction", "unknown_operation"],
                "recoverability": "lossless",
                "before_tokens": 20,
                "after_tokens": 2,
                "stash_keys": [],
                "tokenizer_id": "heuristic-v1",
            })
            with self.assertRaisesRegex(ValueError, "unknown_operation"):
                await sdk.post_tool(request)
            runtime._post_tool_json.assert_called_once()

    async def test_search_path_sharing_exposes_the_typed_operation(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        self.assertTrue(sdk.config.search_path_sharing_enabled)
        original = "crates/long_directory/src/file.rs:42:  matching text  \r\n" * 12
        result = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="Grep",
                content=original,
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.API_RESPONSE,
                output_optimization=OutputOptimization.NONE,
                capabilities=PostToolCapabilities(
                    replace_output=True, recovery=RecoveryMethod(), replace_with_text=True
                ),
                attribution=Attribution("sdk-agent", "sdk-session", "search-1"),
            )
        )
        self.assertEqual(result.applied_operations, (AppliedOperation.SEARCH_PATH_SHARING,))
        self.assertEqual(result.content_type.value, "search_results")
        self.assertEqual(result.recoverability.value, "lossless")
        self.assertEqual(result.stash_keys, ())
        self.assertEqual(result.output.count("42:  matching text  \r\n"), 12)
        self.assertLess(len(result.output), len(original))

    async def test_search_path_sharing_can_be_disabled(self) -> None:
        sdk = self.sdk(rtk_enabled=False, search_path_sharing_enabled=False)
        original = "crates/long_directory/src/file.rs:42:matching text\n" * 12
        result = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="SearchFiles",
                content=original,
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.API_RESPONSE,
                output_optimization=OutputOptimization.NONE,
                capabilities=PostToolCapabilities(
                    replace_output=True, recovery=RecoveryMethod(), replace_with_text=True
                ),
                attribution=Attribution("sdk-agent", "sdk-session", "search-disabled"),
            )
        )
        self.assertFalse(sdk.config.search_path_sharing_enabled)
        self.assertEqual(result.output, original)
        self.assertEqual(result.applied_operations, ())
        self.assertEqual(result.stash_keys, ())

    async def test_diff_defaults_on_recovers_original_and_respects_rtk_ownership(self) -> None:
        original = (
            "diff --git a/f b/f\nindex 123..456 100644\n--- a/f\n+++ b/f\n"
            "@@ -1,12 +1,12 @@\n"
            + (" " + "context" * 20 + "\n") * 10
            + "-old\n+new\n tail\n"
        )
        with patch.dict(os.environ, {"TOKENLESS_DIFF_COMPRESSION_ENABLED": ""}):
            default_sdk = self.sdk(rtk_enabled=False)
        self.assertTrue(default_sdk.config.diff_compression_enabled)
        self.assertTrue(default_sdk.config.html_extraction_enabled)
        disabled_sdk = self.sdk(rtk_enabled=False, diff_compression_enabled=False)
        with patch.dict(os.environ, {"TOKENLESS_DIFF_COMPRESSION_ENABLED": "0"}):
            env_disabled_sdk = self.sdk(rtk_enabled=False)
            enabled_sdk = self.sdk(rtk_enabled=False, diff_compression_enabled=True)
        for sdk, optimization, applied in (
            (default_sdk, OutputOptimization.NONE, True),
            (disabled_sdk, OutputOptimization.NONE, False),
            (env_disabled_sdk, OutputOptimization.NONE, False),
            (enabled_sdk, OutputOptimization.NONE, True),
            (enabled_sdk, OutputOptimization.RTK, False),
        ):
            with self.subTest(enabled=sdk.config.diff_compression_enabled, optimization=optimization):
                attribution = Attribution("sdk-agent", "sdk-session", "diff-1")
                result = await sdk.post_tool(
                    PostToolRequest(
                        result_kind=ResultKind.TOOL,
                        tool_name="Bash",
                        content=original,
                        status=ToolResultStatus.SUCCESS,
                        content_origin=ContentOrigin.COMMAND_OUTPUT,
                        output_optimization=optimization,
                        capabilities=PostToolCapabilities(
                            True, RecoveryMethod.tool("tokenless_retrieve"), True
                        ),
                        attribution=attribution,
                    )
                )
                if applied:
                    self.assertEqual(result.applied_operations, (AppliedOperation.DIFF_REDUCTION,))
                    self.assertEqual(result.recoverability.value, "retrievable")
                    self.assertLess(len(result.output), len(original))
                    self.assertIn("-old\n+new\n tail\n", result.output)
                    self.assertEqual(len(result.stash_keys), 1)
                    recovered = await sdk.retrieve(
                        RetrieveRequest(result.stash_keys[0], frozenset(result.stash_keys), attribution)
                    )
                    self.assertEqual(recovered.payload, original)
                else:
                    self.assertEqual(result.output, original)
                    self.assertEqual(result.applied_operations, ())
                    self.assertEqual(result.stash_keys, ())

    def test_stats_client_is_lazy_and_uses_runtime_data_dir(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        self.assertIsNone(sdk._stats)

        stats = sdk.stats
        self.assertIs(stats, sdk.stats)
        self.assertEqual(stats.status.data_dir, sdk.runtime.data_dir)

    async def test_tabular_pipeline_preserves_all_cells_without_recovery(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        for delimiter in (",", "\t"):
            with self.subTest(delimiter=delimiter):
                original = f"id{delimiter}message\r\n" + "".join(
                    f"{index:04}{delimiter}record-{index}-{'payload ' * 12}\r\n"
                    for index in range(100)
                )
                capabilities = PostToolCapabilities(
                    replace_output=True,
                    recovery=RecoveryMethod.tool("tokenless_retrieve"),
                    replace_with_text=True,
                )
                result = await sdk.post_tool(
                    PostToolRequest(
                        result_kind=ResultKind.TOOL,
                        tool_name="table_query",
                        content=original,
                        status=ToolResultStatus.SUCCESS,
                        content_origin=ContentOrigin.API_RESPONSE,
                        output_optimization=OutputOptimization.NONE,
                        capabilities=capabilities,
                        attribution=Attribution("sdk-agent", "table-session", "table-call"),
                    )
                )
                self.assertEqual(result.applied_operations, (AppliedOperation.TABULAR_COMPACTION,))
                self.assertEqual(result.content_type.value, "tabular")
                self.assertEqual(result.recoverability.value, "lossless")
                self.assertEqual(result.stash_keys, ())
                self.assertNotIn("Incomplete table", result.output)
                self.assertEqual(
                    list(csv.reader(io.StringIO(result.output), delimiter=delimiter)),
                    list(csv.reader(io.StringIO(original), delimiter=delimiter)),
                )
                for kind, optimization in (
                    (ResultKind.RETRIEVE, OutputOptimization.NONE),
                    (ResultKind.TOOL, OutputOptimization.RTK),
                ):
                    bypass = await sdk.post_tool(
                        PostToolRequest(
                            result_kind=kind,
                            tool_name="tokenless_retrieve",
                            content=original,
                            status=ToolResultStatus.SUCCESS,
                            content_origin=ContentOrigin.API_RESPONSE,
                            output_optimization=optimization,
                            capabilities=capabilities,
                            attribution=Attribution("sdk-agent", "table-session", "table-bypass"),
                        )
                    )
                    self.assertEqual(bypass.output, original)
                    self.assertEqual(bypass.applied_operations, ())

    async def test_pre_tool_replacement_capability_wire_encoding(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        sdk._rtk_launcher = Path("/tmp/stub-tokenless")
        response_bytes = json.dumps(
            {
                "protocol_version": 2,
                "operation": "pre_tool",
                "result": {
                    "arguments": {"command": "cargo test"},
                    "action": "passthrough",
                    "output_optimization": "none",
                },
            }
        ).encode("utf-8")
        for capability, expected in (
            (PostToolReplacementCapability.FULL_RETRIEVABLE, None),
            (PostToolReplacementCapability.LOSSLESS_ONLY, "lossless_only"),
            (PostToolReplacementCapability.NONE, "none"),
        ):
            with self.subTest(capability=capability), patch(
                "anolisa_tokenless.sdk._run_compress", return_value=response_bytes
            ) as run_compress:
                await sdk.pre_tool(
                    PreToolRequest(
                        tool_name="shell",
                        arguments={"command": "cargo test"},
                        command_field="command",
                        capabilities=PreToolCapabilities(
                            replace_arguments=True,
                            block_and_suggest=False,
                            post_tool_replacement=capability,
                        ),
                        attribution=Attribution("sdk-agent", "sdk-session", "cap-1"),
                    )
                )
            envelope = json.loads(run_compress.call_args.args[1].decode("utf-8"))
            caps = envelope["input"]["capabilities"]
            if expected is None:
                self.assertNotIn("post_tool_replacement", caps)
            else:
                self.assertEqual(caps["post_tool_replacement"], expected)

    async def test_post_tool_optional_error_fields_wire_encoding(self) -> None:
        sdk = self.sdk(rtk_enabled=False)
        ok_response = json.dumps(
            {
                "output": "raw",
                "disposition": "tool_error",
                "content_type": "build_log",
                "applied_operations": [],
                "recoverability": "lossless",
                "before_tokens": 5,
                "after_tokens": 5,
                "stash_keys": [],
                "tokenizer_id": "heuristic-v1",
                "additional_context": None,
            }
        )
        with patch.object(sdk, "runtime") as runtime:
            runtime._post_tool_json.return_value = ok_response
            await sdk.post_tool(
                PostToolRequest(
                    result_kind=ResultKind.TOOL,
                    tool_name="Bash",
                    content="raw",
                    status=ToolResultStatus.ERROR,
                    content_origin=ContentOrigin.COMMAND_OUTPUT,
                    output_optimization=OutputOptimization.NONE,
                    capabilities=PostToolCapabilities(True, RecoveryMethod(), True),
                    attribution=Attribution("sdk-agent", "sdk-session", "err-default"),
                )
            )
            default_payload = json.loads(runtime._post_tool_json.call_args.args[0])
            for field_name in ("command", "exit_code", "stderr", "original_command", "cwd"):
                self.assertNotIn(field_name, default_payload)

            await sdk.post_tool(
                PostToolRequest(
                    result_kind=ResultKind.TOOL,
                    tool_name="Bash",
                    content="raw",
                    status=ToolResultStatus.ERROR,
                    content_origin=ContentOrigin.COMMAND_OUTPUT,
                    output_optimization=OutputOptimization.NONE,
                    capabilities=PostToolCapabilities(True, RecoveryMethod.shell(), True),
                    attribution=Attribution("sdk-agent", "sdk-session", "err-full"),
                    command="cargo test",
                    exit_code=101,
                    stderr="error: linker command not found",
                    original_command="timeout 30 cargo test",
                    cwd="/work/repo",
                )
            )
            populated_payload = json.loads(runtime._post_tool_json.call_args.args[0])
            self.assertEqual(populated_payload["command"], "cargo test")
            self.assertEqual(populated_payload["exit_code"], 101)
            self.assertEqual(populated_payload["stderr"], "error: linker command not found")
            self.assertEqual(populated_payload["original_command"], "timeout 30 cargo test")
            self.assertEqual(populated_payload["cwd"], "/work/repo")

    async def test_post_tool_honors_disabled_stats_retention_env_overrides(self) -> None:
        records = [
            {"name": "same", "value": index, "message": "x" * 80}
            for index in range(300)
        ]
        original = json.dumps({"items": records}, separators=(",", ":"))
        request = PostToolRequest(
            result_kind=ResultKind.TOOL,
            tool_name="api",
            content=original,
            status=ToolResultStatus.SUCCESS,
            content_origin=ContentOrigin.API_RESPONSE,
            output_optimization=OutputOptimization.NONE,
            capabilities=PostToolCapabilities(
                replace_output=True,
                recovery=RecoveryMethod.tool("tokenless_retrieve"),
                replace_with_text=False,
            ),
            attribution=Attribution("sdk-agent", "sdk-retention", "call-ret"),
        )
        stats_db = Path(self.temporary_directory.name) / "stats.db"
        nanos_per_day = 86_400 * 1_000_000_000

        with patch.dict(
            os.environ,
            {
                "TOKENLESS_STATS_RETENTION_DAYS": "0",
                "TOKENLESS_STATS_TEXT_RETENTION_DAYS": "0",
            },
        ):
            seed_sdk = self.sdk(rtk_enabled=False)
            await seed_sdk.post_tool(request)
            await seed_sdk.post_tool(request)
            # Release the bundled-SQLite runtime before opening stdlib sqlite3 on
            # the same WAL database in this process; closing a second libsqlite3
            # instance on POSIX unlinks -wal/-shm out from under an open handle.
            del seed_sdk
            gc.collect()

            conn = sqlite3.connect(stats_db)
            try:
                row_ids = [
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM stats ORDER BY id ASC"
                    ).fetchall()
                ]
                self.assertEqual(len(row_ids), 2)
                expired_id, mid_id = row_ids
                conn.execute(
                    "UPDATE stats SET timestamp_ns = timestamp_ns - ? WHERE id = ?",
                    (45 * nanos_per_day, expired_id),
                )
                conn.execute(
                    "UPDATE stats SET timestamp_ns = timestamp_ns - ? WHERE id = ?",
                    (15 * nanos_per_day, mid_id),
                )
                conn.commit()
            finally:
                conn.close()

            sdk = self.sdk(rtk_enabled=False)
            for _ in range(62):
                await sdk.post_tool(request)

            self.assertEqual(sdk.stats.status.records, 64)
            expired_record = sdk.stats.show(expired_id)
            mid_record = sdk.stats.show(mid_id)
            self.assertIsNotNone(expired_record.before_text)
            self.assertIsNotNone(expired_record.after_text)
            self.assertIsNotNone(mid_record.before_text)
            self.assertIsNotNone(mid_record.after_text)

    async def test_rollout_and_exclude_commands_consistent_across_pre_and_post_tool(
        self,
    ) -> None:
        with self.assertRaises(TypeError):
            TokenlessConfig(exclude_commands="pytest")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            RtkRolloutConfig(vcs="shadow_bypass")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            TokenlessConfig(rtk_rollout={"unknown": "pretool_rtk"})  # type: ignore[arg-type]

        rollout = RtkRolloutConfig(
            vcs=DomainRolloutMode.POSTTOOL_NATIVE,
            cloud_net=DomainRolloutMode.POSTTOOL_NATIVE,
        )
        sdk = self.sdk(
            rtk_enabled=False,
            rtk_rollout=rollout,
            exclude_commands=("custom-cli", "cargo xtask"),
        )
        sdk._rtk_launcher = Path("/tmp/stub-tokenless")
        response_bytes = json.dumps(
            {
                "protocol_version": 2,
                "operation": "pre_tool",
                "result": {
                    "arguments": {"command": "git status"},
                    "action": "passthrough",
                    "output_optimization": "none",
                },
            }
        ).encode("utf-8")
        with patch(
            "anolisa_tokenless.sdk._run_compress", return_value=response_bytes
        ) as run_compress:
            await sdk.pre_tool(self.pre_tool_request("git status"))
        self.assertEqual(
            json.loads(run_compress.call_args.kwargs["rtk_rollout_json"]),
            rollout.as_dict(),
        )
        self.assertEqual(
            json.loads(run_compress.call_args.kwargs["exclude_commands_json"]),
            ["custom-cli", "cargo xtask"],
        )

        payload = json.dumps(
            [{"index": i, "payload": "x" * 40} for i in range(30)],
            indent=2,
        )
        capabilities = PostToolCapabilities(
            replace_output=True,
            recovery=RecoveryMethod.tool("tokenless_retrieve"),
            replace_with_text=True,
        )
        excluded = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="Bash",
                content=payload,
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.COMMAND_OUTPUT,
                output_optimization=OutputOptimization.NONE,
                capabilities=capabilities,
                attribution=Attribution("sdk-agent", "exclude-session", "call-1"),
                command="timeout 30 custom-cli --json",
            )
        )
        self.assertEqual(excluded.disposition.value, "passthrough")
        self.assertEqual(excluded.output, payload)
        self.assertEqual(excluded.applied_operations, ())

        allowed = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="Bash",
                content=payload,
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.COMMAND_OUTPUT,
                output_optimization=OutputOptimization.NONE,
                capabilities=capabilities,
                attribution=Attribution("sdk-agent", "exclude-session", "call-2"),
                command="other-cli --json",
            )
        )
        self.assertEqual(allowed.disposition.value, "applied")
        self.assertLess(len(allowed.output), len(payload))

        with patch.dict(
            os.environ,
            {
                "TOKENLESS_RTK_ROLLOUT": json.dumps({"lint": "posttool_native"}),
                "TOKENLESS_EXCLUDE_COMMANDS": json.dumps(["env-only-cli"]),
            },
        ):
            env_config = TokenlessConfig(data_dir=Path(self.temporary_directory.name))
        self.assertEqual(env_config.rtk_rollout.lint, DomainRolloutMode.POSTTOOL_NATIVE)
        self.assertEqual(env_config.exclude_commands, ("env-only-cli",))

        with patch(
            "anolisa_tokenless.sdk._load_policy_config",
            return_value=json.dumps(
                {
                    "rtk_rollout": {"lint": "posttool_native"},
                    "exclude_commands": ["cached-cli"],
                }
            ),
        ) as load_policy:
            single_load = TokenlessConfig(data_dir=Path(self.temporary_directory.name))
            explicit_config = TokenlessConfig(
                data_dir=Path(self.temporary_directory.name),
                rtk_rollout=rollout,
                exclude_commands=(),
            )
        self.assertEqual(load_policy.call_count, 1)
        self.assertEqual(single_load.exclude_commands, ("cached-cli",))
        self.assertEqual(explicit_config.exclude_commands, ())

    async def test_embedded_content_and_exclude_commands_coexist_on_same_sdk(self) -> None:
        cargo_lines = [
            f"   Compiling sdk-mod-{idx:02d} v0.1.{idx} (/work/sdk-mod)"
            for idx in range(1, 33)
        ] + [
            "error[E0308]: mismatched types",
            "  --> src/lib.rs:4:5",
            "   |",
            "4  |     1",
            "   |     ^ expected `()`, found integer",
            "error: could not compile `sdk-mod` (lib) due to 1 previous error",
        ]
        cargo_log = "\n".join(cargo_lines) + "\n"
        payload = json.dumps({"status": "failed", "stdout": cargo_log})
        capabilities = PostToolCapabilities(
            replace_output=True,
            recovery=RecoveryMethod.tool("tokenless_retrieve"),
            replace_with_text=False,
        )
        sdk = self.sdk(
            rtk_enabled=False,
            embedded_content_enabled=True,
            exclude_commands=("custom-cli", "cat"),
        )
        self.assertTrue(sdk.config.embedded_content_enabled)
        self.assertEqual(sdk.config.exclude_commands, ("custom-cli", "cat"))

        excluded = await sdk.post_tool(
            PostToolRequest(
                result_kind=ResultKind.TOOL,
                tool_name="Bash",
                content=payload,
                status=ToolResultStatus.SUCCESS,
                content_origin=ContentOrigin.COMMAND_OUTPUT,
                output_optimization=OutputOptimization.NONE,
                capabilities=capabilities,
                attribution=Attribution("sdk-agent", "coexist-session", "call-1"),
                command="timeout 15 custom-cli --json",
            )
        )
        self.assertEqual(excluded.disposition.value, "passthrough")
        self.assertEqual(excluded.output, payload)
        self.assertEqual(excluded.applied_operations, ())
        self.assertEqual(excluded.stash_keys, ())

        for idx, (origin, cmd) in enumerate(
            [
                (ContentOrigin.COMMAND_OUTPUT, "other-cli --json"),
                (ContentOrigin.API_RESPONSE, "custom-cli --json"),
            ],
            start=2,
        ):
            attr = Attribution("sdk-agent", "coexist-session", f"call-{idx}")
            routed = await sdk.post_tool(
                PostToolRequest(
                    result_kind=ResultKind.TOOL,
                    tool_name="Bash",
                    content=payload,
                    status=ToolResultStatus.SUCCESS,
                    content_origin=origin,
                    output_optimization=OutputOptimization.NONE,
                    capabilities=capabilities,
                    attribution=attr,
                    command=cmd,
                )
            )
            self.assertEqual(routed.disposition.value, "applied")
            self.assertEqual(
                tuple(op.value for op in routed.applied_operations),
                ("build_log_reduction",),
            )
            self.assertEqual(len(routed.stash_keys), 1)
            rendered = json.loads(routed.output)
            self.assertTrue(rendered["stdout"].startswith("[Build log reduced; "))
            restored = await sdk.retrieve(
                RetrieveRequest(
                    routed.stash_keys[0],
                    frozenset(routed.stash_keys),
                    attr,
                )
            )
            self.assertEqual(restored.payload, cargo_log)



if __name__ == "__main__":
    unittest.main()
