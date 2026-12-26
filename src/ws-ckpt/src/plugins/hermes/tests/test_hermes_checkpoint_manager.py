"""Tests for hermes plugin checkpoint_manager module."""

import json
from unittest.mock import MagicMock, patch

import pytest

from hermes.checkpoint_manager import (
    CheckpointManager,
    CheckpointResult,
    CommandOutput,
    map_error_to_message,
    resolve_workspace_path,
)
from hermes.config import HermesPluginConfig


# ---------------------------------------------------------------------------
# map_error_to_message
# ---------------------------------------------------------------------------


class TestMapErrorToMessage:
    def test_binary_not_found(self):
        assert "CLI not found" in map_error_to_message("binary not found")

    def test_not_found_on_path(self):
        assert "CLI not found" in map_error_to_message("ws-ckpt not found on PATH")

    def test_timeout(self):
        assert "timed out" in map_error_to_message("Command timeout reached")

    def test_already_exists(self):
        assert "already exists" in map_error_to_message("snapshot already exists").lower()

    def test_active_write(self):
        msg = map_error_to_message("active write operations detected")
        assert "retry" in msg.lower()

    def test_write_operations(self):
        msg = map_error_to_message("workspace has write operations pending")
        assert "retry" in msg.lower()

    def test_insufficient(self):
        assert "disk space" in map_error_to_message("Insufficient disk space").lower()

    def test_cwd_scan_failed(self):
        msg = map_error_to_message("cwd scan failed: io error")
        assert "retryable" in msg.lower()

    @pytest.mark.parametrize("code", ["UnsupportedWorkspacePath", "InternalError"])
    def test_path_encoding_error_precedes_generic_filename_substrings(self, code):
        token = r"./snap/timeout-insufficient\\377"
        stderr = (
            f'\x1b[31mError [{code}]: rename destination cannot be represented as UTF-8: '
            f'"{token}"\x1b[0m'
        )
        msg = map_error_to_message(stderr, {"id": "snap1"})
        assert "NOT retryable until the filename is fixed" in msg
        assert "rename destination" in msg
        assert token in msg
        assert "snap1" in msg
        assert "\x1b" not in msg

    def test_snapshot_not_found_keeps_id_even_when_id_contains_timeout(self):
        stderr = "Error [SnapshotNotFound]: snapshot not found: timeout-fix"
        msg = map_error_to_message(stderr)
        assert "Snapshot 'timeout-fix' not found." in msg
        assert "timed out" not in msg.lower()

    def test_workspace_not_found_keeps_path_containing_timeout(self):
        stderr = "Error [WorkspaceNotFound]: workspace not found: /tmp/timeout-ws"
        msg = map_error_to_message(stderr)
        assert "Workspace not found." in msg
        assert "timed out" not in msg.lower()

    def test_generic_error_with_timeout_in_path_is_not_misclassified(self):
        msg = map_error_to_message("failed to read /tmp/timeout-fix/config.toml")
        assert "timed out" not in msg.lower()
        assert "/tmp/timeout-fix/config.toml" in msg

    @pytest.mark.parametrize(
        "snapshot_id",
        ["timeout-fix", "active write", "already exists", "timeout", " timeout "],
    )
    @pytest.mark.parametrize("typed", [True, False])
    def test_snapshot_not_found_id_takes_priority_over_generic_keywords(
        self, snapshot_id, typed
    ):
        prefix = "Error [SnapshotNotFound]: " if typed else ""
        stderr = f"{prefix}snapshot not found: {snapshot_id}"
        msg = map_error_to_message(stderr)
        assert msg == f"Snapshot '{snapshot_id}' not found."
        assert "timed out" not in msg.lower()

    def test_typed_snapshot_not_found_drops_only_line_endings(self):
        for ending in ("", "\n", "\r\n"):
            stderr = (
                "Error [SnapshotNotFound]: snapshot not found:  timeout " + ending
            )
            assert (
                map_error_to_message(stderr)
                == "Snapshot ' timeout ' not found."
            )

    def test_real_timeout_diagnostics_still_map(self):
        for stderr in (
            "Command timed out after 240 seconds",
            "Timed out reading frame payload after 30s",
            "Command timeout reached",
            "timeout occurred",
        ):
            assert "timed out" in map_error_to_message(stderr).lower()

    def test_have_cwd_inside_workspace(self):
        msg = map_error_to_message("processes have cwd inside workspace")
        assert "NOT retryable" in msg

    def test_daemon_not_running(self):
        assert "not responding" in map_error_to_message("daemon is not running")

    def test_daemon_starting_up(self):
        assert "not responding" in map_error_to_message("daemon is starting up")

    def test_snapshot_not_found(self):
        assert "not found" in map_error_to_message("Snapshot not found").lower()

    def test_workspace_not_found(self):
        assert "not found" in map_error_to_message("Workspace not found").lower()

    def test_generic_error(self):
        msg = map_error_to_message("some random error")
        assert "some random error" in msg

    def test_with_context(self):
        msg = map_error_to_message("timeout occurred", {"id": "snap1"})
        assert "snap1" in msg

    def test_binary_not_found_priority_over_snapshot(self):
        msg = map_error_to_message("binary not found on path, snapshot not found")
        assert "CLI not found" in msg

    def test_workspace_not_found_path_keywords_take_priority(self):
        for keyword in (
            "snapshot",
            "timeout",
            "already exists",
            "active write",
            "insufficient",
            "cwd scan failed",
            "have cwd inside workspace",
            "daemon is not running",
        ):
            stderr = f"Error [WorkspaceNotFound]: workspace not found: /tmp/{keyword}-ws"
            msg = map_error_to_message(stderr)
            assert msg == "Workspace not found."
            assert "Snapshot" not in msg
            assert "timed out" not in msg.lower()

    def test_structured_workspace_not_found_variants(self):
        for stderr in (
            "Error [WorkspaceNotFound]: not found",
            "workspace not found: /tmp/snapshot",
            "list failed [WorkspaceNotFound]: workspace not found: /tmp/timeout",
        ):
            msg = map_error_to_message(stderr, {"id": "ws1"})
            assert msg.startswith("Workspace not found.")
            assert "ws1" in msg

    def test_snapshot_not_found_in_workspace_form_keeps_id(self):
        for stderr, expected in (
            ("snapshot not found in ws1: snap1", "Snapshot 'snap1' not found."),
            (
                "Error [SnapshotNotFound]: snapshot not found in ws1: timeout-snap",
                "Snapshot 'timeout-snap' not found.",
            ),
        ):
            msg = map_error_to_message(stderr)
            assert msg == expected
            assert "timed out" not in msg.lower()

    def test_default_error_strips_ansi_without_prefix(self):
        for stderr, expected in (
            ("\x1b[31mred error\x1b[0m", "red error"),
            ("some random error", "some random error"),
        ):
            assert map_error_to_message(stderr) == expected

    def test_typed_snapshot_not_found_variants_keep_actionable_diagnostic(self):
        for detail in (
            "ambiguous snapshot prefix 'snap': 2 matches",
            "Snapshot 'snap1' is unavailable: subvolume is missing",
            "snapshot 'snap1' matches in multiple workspaces, please specify --workspace/-w",
            "snapshot subvolume is missing: snap1; record removed",
            "no head set — no lineage available, use --snapshot instead",
            "lineage chain broken at depth 2 (parent_id is None)",
            "parent snapshot 'snap1' not found in index",
            "lineage cycle detected at snapshot 'snap1'",
        ):
            stderr = f"Error [SnapshotNotFound]: {detail}"
            msg = map_error_to_message(stderr, {"id": "ancestors=5"})
            assert detail in msg
            assert "Snapshot 'ancestors=5' not found." not in msg
            assert "Snapshot not found." not in msg

    def test_typed_snapshot_not_found_variants_strip_ansi(self):
        msg = map_error_to_message(
            "\x1b[31mError [SnapshotNotFound]: ambiguous snapshot prefix 'snap': 2 matches\x1b[0m"
        )
        assert "ambiguous snapshot prefix 'snap': 2 matches" in msg
        assert "\x1b" not in msg

    def test_typed_workspace_not_found_wins_over_snapshot_pattern_in_path(self):
        msg = map_error_to_message(
            "Error [WorkspaceNotFound]: workspace not found: /tmp/snapshot not found: ws"
        )
        assert msg == "Workspace not found."
        assert "Snapshot" not in msg

    def test_ansi_colored_timeout_still_maps(self):
        msg = map_error_to_message(
            "\x1b[31mTimed out reading frame payload after 30s\x1b[0m"
        )
        assert msg == "Command timed out."

    @pytest.mark.parametrize("stderr", ["", "   ", "\n\t"])
    def test_blank_diagnostic_returns_non_empty_fallback(self, stderr: str):
        assert map_error_to_message(stderr) == "ws-ckpt command failed."
        assert map_error_to_message(stderr, {"id": "s1"}) == (
            'ws-ckpt command failed. (context: {"id": "s1"})'
        )


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


class TestDataclasses:
    def test_command_output(self):
        out = CommandOutput(exit_code=0, stdout="ok", stderr="")
        assert out.exit_code == 0
        assert out.stdout == "ok"

    def test_checkpoint_result_defaults(self):
        r = CheckpointResult(success=True, message="done")
        assert r.snapshot == ""
        assert r.skipped is False
        assert r.reason is None


# ---------------------------------------------------------------------------
# CheckpointManager
# ---------------------------------------------------------------------------


class TestCheckpointManager:
    def _make(self, workspace="/ws", auto=False):
        cfg = HermesPluginConfig(workspace=workspace, auto_checkpoint=auto)
        manager = CheckpointManager(cfg)
        manager._checkpoint_cli_supported = True
        return manager

    def test_config_property(self):
        mgr = self._make("/my/ws", True)
        assert mgr.config.workspace == "/my/ws"
        assert mgr.config.auto_checkpoint is True

    def test_set_workspace(self):
        mgr = self._make()
        mgr.set_workspace("/new")
        assert mgr.config.workspace == "/new"

    def test_set_auto_checkpoint(self):
        mgr = self._make()
        mgr.set_auto_checkpoint(True)
        assert mgr.config.auto_checkpoint is True

    def test_advance_turn(self):
        mgr = self._make()
        assert mgr.advance_turn() == 1
        assert mgr.advance_turn() == 2
        assert mgr.advance_turn() == 3

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_run_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
        mgr = self._make("/ws")
        out = mgr.init_workspace()
        assert out.exit_code == 0
        assert out.stdout == "ok"
        assert mock_run.call_args.kwargs["timeout"] == 240

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_run_timeout(self, mock_run):
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="ws-ckpt", timeout=240)
        mgr = self._make("/ws")
        out = mgr.init_workspace()
        assert out.exit_code == 1
        assert "timed out" in out.stderr.lower()

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_run_file_not_found(self, mock_run):
        mock_run.side_effect = FileNotFoundError()
        mgr = self._make("/ws")
        out = mgr.init_workspace()
        assert out.exit_code == 127
        assert "not found" in out.stderr.lower()

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_run_generic_exception(self, mock_run):
        mock_run.side_effect = RuntimeError("boom")
        mgr = self._make("/ws")
        out = mgr.init_workspace()
        assert out.exit_code == 1
        assert "boom" in out.stderr

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_init_workspace_args(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mgr = self._make("/my/workspace")
        mgr.init_workspace()
        args = mock_run.call_args[0][0]
        assert args == ["ws-ckpt", "init", "--workspace", "/my/workspace"]

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_init_workspace_explicit_path_override(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mgr = self._make("ws-default")
        mgr.init_workspace(workspace="/resolved/ws")
        args = mock_run.call_args[0][0]
        assert args == ["ws-ckpt", "init", "--workspace", "/resolved/ws"]
        assert mgr.config.workspace == "ws-default"

    @pytest.mark.parametrize("snapshot_id", [
        "abc123",
        "Empty workspace, no snapshot created.",
        "周报 Empty workspace, no snapshot created. 备份",
    ])
    def test_create_checkpoint_success(self, snapshot_id: str) -> None:
        payload = json.dumps({
            "schema": "ws-ckpt.checkpoint.v1", "status": "succeeded",
            "created": True, "snapshot_id": snapshot_id,
        })
        mgr = CheckpointManager(HermesPluginConfig(workspace="/ws", auto_checkpoint=True))
        version = CommandOutput(0, "ws-ckpt 0.8.0\n", "")
        created = CommandOutput(0, payload, "Empty workspace, no snapshot created.")
        with patch.object(mgr, "_run", side_effect=[version, created, created]) as run:
            for _ in range(2):
                result = mgr.create_checkpoint(snapshot_id, "test")
                assert result.success and not result.skipped
                assert result.snapshot == snapshot_id
            assert run.call_count == 3
            assert run.call_args_list[0].args[0] == ["--version"]
            assert "--json" in run.call_args.args[0]

    @pytest.mark.parametrize("version", ["ws-ckpt 0.7.9", "invalid"])
    def test_unsupported_cli_does_not_create_checkpoint(self, version: str) -> None:
        mgr = CheckpointManager(HermesPluginConfig(workspace="/ws", auto_checkpoint=True))
        with patch.object(mgr, "_run", return_value=CommandOutput(0, version, "")) as run:
            result = mgr.create_checkpoint("test")
            assert not result.success and "0.8.0" in result.message
            run.assert_called_once_with(["--version"])

    def test_version_probe_silent_failure_reports_exit_code(self) -> None:
        mgr = CheckpointManager(HermesPluginConfig(workspace="/ws", auto_checkpoint=True))
        with patch.object(
            mgr, "_run", return_value=CommandOutput(2, "", "")
        ) as run:
            result = mgr.create_checkpoint("test")
        assert not result.success
        assert result.message == "ws-ckpt --version exited with code 2"
        run.assert_called_once_with(["--version"])

    def test_checkpoint_json_outcomes(self) -> None:
        def response(exit_code: int, **fields: object) -> CommandOutput:
            payload = json.dumps({"schema": "ws-ckpt.checkpoint.v1", **fields})
            return CommandOutput(exit_code, payload, "")

        replies = [
            CommandOutput(0, "ws-ckpt 1.0.0", ""),
            response(0, status="skipped", created=False, reason="No files to save"),
            response(1, status="unknown", created=None, code="IpcError", message="timeout"),
            response(2, status="known_no_effect", created=False, code="WorkspaceNotFound", message="gone"),
            CommandOutput(0, "not JSON", ""),
            response(0, status="succeeded", created=True, snapshot_id="wrong"),
            response(0, schema="other", status="succeeded", created=True, snapshot_id="s1"),
        ]
        mgr = CheckpointManager(HermesPluginConfig(workspace="/ws", auto_checkpoint=True))
        with patch.object(mgr, "_run", side_effect=replies):
            skipped = mgr.create_checkpoint("empty")
            assert skipped.success and skipped.skipped and not skipped.snapshot
            assert skipped.reason == skipped.message == "No files to save"
            lost = mgr.create_checkpoint("lost")
            assert not lost.success and not lost.skipped and not lost.snapshot
            assert "unknown" in lost.message and "ws-ckpt list" in lost.message
            assert "retry" in lost.message
            failed = mgr.create_checkpoint("fail")
            assert not failed.success and "Workspace not found" in failed.message
            for _ in range(3):
                assert not mgr.create_checkpoint("s1").success

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_create_checkpoint_with_metadata(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mgr = self._make("/ws")
        mgr.create_checkpoint(snapshot_id="s1", message="m", metadata={"turn": 1})
        args = mock_run.call_args[0][0]
        assert "--metadata" in args

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_checkpoint_keeps_bullets_in_one_message_argument(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        message = "- first item\n- second item"
        self._make("/ws").create_checkpoint("s1", message, {"turn": 1})
        args = mock_run.call_args[0][0]
        assert args[-3:] == [f"--message={message}", "--metadata", '{"turn": 1}']

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_init_and_checkpoint_attach_leading_dash_option_values(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mgr = self._make("-dir")
        mgr.init_workspace()
        assert mock_run.call_args[0][0] == ["ws-ckpt", "init", "--workspace=-dir"]

        mgr.create_checkpoint(snapshot_id="-snap1", message="-bullet")
        assert mock_run.call_args[0][0] == [
            "ws-ckpt",
            "checkpoint",
            "--json",
            "--workspace=-dir",
            "--snapshot=-snap1",
            "--message=-bullet",
        ]

    @patch("hermes.checkpoint_manager.get_manager")
    def test_resolve_workspace_path_attaches_leading_dash_workspace(self, mock_get_manager):
        mgr = MagicMock()
        mgr._run.return_value = MagicMock(
            exit_code=0,
            stdout='{"workspaces": [{"path": "/resolved/-ws"}]}',
            stderr="",
        )
        mock_get_manager.return_value = mgr
        assert resolve_workspace_path("-ws") == "/resolved/-ws"
        mgr._run.assert_called_once_with(
            ["status", "--workspace=-ws", "--format", "json"]
        )

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_create_checkpoint_failure(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="snapshot already exists")
        mgr = self._make("/ws")
        result = mgr.create_checkpoint(snapshot_id="dup")
        assert result.success is False
        assert "already exists" in result.message.lower()

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_create_checkpoint_no_message(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mgr = self._make("/ws")
        mgr.create_checkpoint(snapshot_id="s1")
        args = mock_run.call_args[0][0]
        assert "--message" not in args

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_create_checkpoint_truncates_message(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mgr = self._make("/ws")
        long_msg = "x" * 200
        mgr.create_checkpoint(snapshot_id="s1", message=long_msg)
        args = mock_run.call_args[0][0]
        msg_idx = args.index("--message") + 1
        assert len(args[msg_idx]) == 80

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_create_checkpoint_keeps_caller_truncation_marker(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mgr = self._make("/ws")
        # The turn-end hook already shortened the message and marked it.
        mgr.create_checkpoint(snapshot_id="s1", message="x" * 80 + "...")
        args = mock_run.call_args[0][0]
        msg_idx = args.index("--message") + 1
        assert len(args[msg_idx]) == 80
        assert args[msg_idx].endswith("...")

    @patch("hermes.checkpoint_manager.subprocess.run")
    def test_create_checkpoint_leaves_short_message_alone(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mgr = self._make("/ws")
        mgr.create_checkpoint(snapshot_id="s1", message="agent turn")
        args = mock_run.call_args[0][0]
        assert args[args.index("--message") + 1] == "agent turn"


class TestResolveWorkspacePathControlChars:
    @pytest.mark.parametrize(
        "bad_ws",
        ["/ws\n* * * * * cmd", "/ws\rdir", "/ws\tdir", "ws\nid", "/ws\x7fdel"],
    )
    def test_rejects_control_characters(self, bad_ws):
        with pytest.raises(ValueError, match="control"):
            resolve_workspace_path(bad_ws)


class TestResolveWorkspacePathSilentFailure:
    def test_status_failure_without_output_reports_exit_code(self):
        mgr = MagicMock()
        mgr._run.return_value = CommandOutput(1, "", "")
        with patch("hermes.checkpoint_manager.get_manager", return_value=mgr):
            with pytest.raises(ValueError, match="ws-ckpt status exited with code 1"):
                resolve_workspace_path("ws-abc123")
        mgr._run.assert_called_once_with(
            ["status", "--workspace", "ws-abc123", "--format", "json"]
        )

    def test_status_failure_prefers_stderr_over_stdout(self):
        mgr = MagicMock()
        mgr._run.return_value = CommandOutput(
            1, "partial stdout", "Error [WorkspaceNotFound]: gone"
        )
        with patch("hermes.checkpoint_manager.get_manager", return_value=mgr):
            with pytest.raises(ValueError, match="Error \\[WorkspaceNotFound\\]: gone"):
                resolve_workspace_path("ws-abc123")
