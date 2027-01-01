"""Tests for hermes plugin __init__ module (hooks + register)."""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

import hermes as h
from hermes.checkpoint_manager import (
    CheckpointManager,
    CheckpointResult,
    CommandOutput,
)
from hermes.config import HermesPluginConfig


@pytest.fixture(autouse=True)
def isolate_pending_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(h, "_last_user_message", {})


# ---------------------------------------------------------------------------
# _cwd_inside_workspace
# ---------------------------------------------------------------------------


class TestCwdInsideWorkspace:
    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws/subdir")
    def test_inside(self, _):
        from hermes.checkpoint_manager import cwd_inside_workspace

        inside, cwd = cwd_inside_workspace("/ws")
        assert inside is True
        assert cwd == "/ws/subdir"

    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws")
    def test_exact_match(self, _):
        from hermes.checkpoint_manager import cwd_inside_workspace

        inside, _ = cwd_inside_workspace("/ws")
        assert inside is True

    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/other")
    def test_outside(self, _):
        from hermes.checkpoint_manager import cwd_inside_workspace

        inside, _ = cwd_inside_workspace("/ws")
        assert inside is False

    @patch("hermes.checkpoint_manager.os.getcwd", side_effect=FileNotFoundError)
    def test_getcwd_fails(self, _):
        from hermes.checkpoint_manager import cwd_inside_workspace

        inside, cwd = cwd_inside_workspace("/ws")
        assert inside is False
        assert cwd == ""

    @pytest.mark.parametrize("workspace", ["", "   ", "\t\n"])
    def test_empty_or_whitespace_workspace_is_not_inside(self, workspace):
        from hermes.checkpoint_manager import cwd_inside_workspace

        with patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws/subdir"):
            inside, cwd = cwd_inside_workspace(workspace)
        assert inside is False
        assert cwd == "/ws/subdir"

    @pytest.mark.parametrize("workspace", ["", "   "])
    def test_resolve_workspace_path_rejects_empty_and_whitespace(self, workspace):
        from hermes.checkpoint_manager import resolve_workspace_path

        with patch("hermes.checkpoint_manager.get_manager") as mock_get_mgr:
            with pytest.raises(ValueError, match="empty"):
                resolve_workspace_path(workspace)
            mock_get_mgr.assert_not_called()

    def test_resolve_workspace_path_rejects_nul_character(self):
        from hermes.checkpoint_manager import resolve_workspace_path

        with patch("hermes.checkpoint_manager.get_manager") as mock_get_mgr:
            with pytest.raises(ValueError, match="NUL"):
                resolve_workspace_path("/tmp/a\x00b")
            mock_get_mgr.assert_not_called()

    @pytest.mark.parametrize("exc", [ValueError("embedded null"), OSError("EACCES"), RuntimeError("loop")])
    def test_cwd_inside_workspace_does_not_swallow_resolution_errors(self, exc):
        from hermes.checkpoint_manager import cwd_inside_workspace

        with patch("hermes.checkpoint_manager.os.getcwd", return_value="/other"), patch(
            "hermes.checkpoint_manager.Path.resolve",
            side_effect=[MagicMock(), exc],
        ):
            with pytest.raises(type(exc)):
                cwd_inside_workspace("/ws")


class TestCwdInsideWorkspaceReason:
    def test_format(self):
        from hermes.checkpoint_manager import cwd_inside_workspace_reason

        msg = cwd_inside_workspace_reason("/ws/sub", "/ws")
        assert "cwd=" in msg
        assert "workspace=" in msg
        assert "inode" in msg


# ---------------------------------------------------------------------------
# _on_pre_llm_call
# ---------------------------------------------------------------------------


class TestOnPreLlmCall:
    def test_captures_message(self) -> None:
        h._on_pre_llm_call(user_message="hello world", session_id="a")
        assert h._last_user_message == {"a": "hello world"}

    def test_updates_only_current_session(self) -> None:
        h._on_pre_llm_call(user_message="first A message", session_id="a")
        h._on_pre_llm_call(user_message="B message", session_id="b")
        h._on_pre_llm_call(user_message="latest A message", session_id="a")
        assert h._last_user_message == {"a": "latest A message", "b": "B message"}

    @pytest.mark.parametrize("session_id", ["", None])
    def test_does_not_cache_without_session_id(self, session_id: str | None) -> None:
        h._on_pre_llm_call(user_message="A message", session_id="a")
        h._on_pre_llm_call(user_message="unattributed", session_id=session_id)
        assert h._last_user_message == {"a": "A message"}


# ---------------------------------------------------------------------------
# _on_session_end
# ---------------------------------------------------------------------------


class TestOnSessionEnd:
    @pytest.fixture
    def manager(self) -> Iterator[MagicMock]:
        cfg = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mgr.take_rollback_workspaces.return_value = set()
        mgr.advance_turn.return_value = 1
        mgr.create_checkpoint.return_value = CheckpointResult(
            success=True, message="ok", snapshot="s1"
        )
        with patch("hermes.get_manager", return_value=mgr):
            yield mgr

    @pytest.mark.parametrize("length", [80, 81, 200])
    def test_truncates_long_message(self, manager: MagicMock, length: int) -> None:
        h._on_pre_llm_call(user_message="x" * length, session_id="a")
        h._on_session_end(session_id="a")

        expected = "x" * min(length, 80) + ("..." if length > 80 else "")
        assert manager.create_checkpoint.call_args.kwargs["message"] == expected

    @pytest.mark.parametrize("message", ["", None, 123])
    def test_empty_message_fallback(
        self, manager: MagicMock, message: str | None | int
    ) -> None:
        h._on_pre_llm_call(user_message=message, session_id="a")
        h._on_session_end(session_id="a")
        assert manager.create_checkpoint.call_args.kwargs["message"] == "agent turn"

    @pytest.mark.parametrize("end_order", [("a", "b"), ("b", "a")])
    def test_interleaved_sessions_use_own_messages(
        self, manager: MagicMock, end_order: tuple[str, str]
    ) -> None:
        h._on_pre_llm_call(user_message="update config", session_id="a")
        h._on_pre_llm_call(user_message="write report", session_id="b")
        for session_id in end_order:
            h._on_session_end(session_id=session_id)
        assert [
            call.kwargs["message"] for call in manager.create_checkpoint.call_args_list
        ] == [
            {"a": "update config", "b": "write report"}[session_id]
            for session_id in end_order
        ]
        assert h._last_user_message == {}

    @pytest.mark.parametrize("session_id", ["", None, "unknown"])
    def test_missing_identity_or_message_uses_fallback(
        self, manager: MagicMock, session_id: str | None
    ) -> None:
        h._on_pre_llm_call(user_message="A message", session_id="a")
        h._on_pre_llm_call(user_message="unattributed")
        h._on_session_end(session_id=session_id)
        h._on_session_end(session_id="a")
        assert [
            call.kwargs["message"] for call in manager.create_checkpoint.call_args_list
        ] == ["agent turn", "A message"]

    def test_repeated_end_does_not_reuse_message(self, manager: MagicMock) -> None:
        h._on_pre_llm_call(user_message="A message", session_id="a")
        h._on_session_end(session_id="a")
        h._on_session_end(session_id="a")
        assert [
            call.kwargs["message"] for call in manager.create_checkpoint.call_args_list
        ] == ["A message", "agent turn"]

    @pytest.mark.parametrize("skip_reason", ["auto_disabled", "rollback"])
    def test_skipped_checkpoint_clears_only_current_session(
        self, manager: MagicMock, skip_reason: str
    ) -> None:
        h._on_pre_llm_call(user_message="stale A message", session_id="a")
        h._on_pre_llm_call(user_message="B message", session_id="b")
        if skip_reason == "auto_disabled":
            manager.config.auto_checkpoint = False
        else:
            manager.take_rollback_workspaces.return_value = {"/ws"}
        with patch("hermes.resolve_workspace_path", return_value="/ws"), patch(
            "hermes.workspace_registration_path", return_value="/ws"
        ):
            h._on_session_end(session_id="a")
        manager.create_checkpoint.assert_not_called()
        manager.advance_turn.assert_not_called()
        manager.take_rollback_workspaces.assert_called_once_with("a")
        assert h._last_user_message == {"b": "B message"}

        manager.config.auto_checkpoint = True
        manager.take_rollback_workspaces.return_value = set()
        h._on_session_end(session_id="a")
        h._on_session_end(session_id="b")
        assert [
            call.kwargs["message"] for call in manager.create_checkpoint.call_args_list
        ] == ["agent turn", "B message"]

    @pytest.mark.parametrize("workspace", ["", "   "])
    def test_skips_when_workspace_empty_or_whitespace(
        self, manager: MagicMock, workspace: str
    ) -> None:
        manager.config.workspace = workspace
        h._on_pre_llm_call(user_message="pending A", session_id="a")
        h._on_pre_llm_call(user_message="pending B", session_id="b")

        h._on_session_end(session_id="a")

        manager.set_auto_checkpoint.assert_not_called()
        manager.advance_turn.assert_not_called()
        manager.create_checkpoint.assert_not_called()
        manager.take_rollback_workspaces.assert_called_once_with("a")
        assert h._last_user_message == {"b": "pending B"}

    def test_skips_when_cwd_inside_workspace(self, manager: MagicMock) -> None:
        h._on_pre_llm_call(user_message="pending A", session_id="a")

        with patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws/sub"):
            h._on_session_end(session_id="a")

        manager.set_auto_checkpoint.assert_not_called()
        manager.advance_turn.assert_not_called()
        manager.create_checkpoint.assert_not_called()
        assert h._last_user_message == {}

    def test_skips_when_cwd_inside_resolved_bare_workspace(
        self, manager: MagicMock
    ) -> None:
        manager.config.workspace = "ws-default"
        with patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws/sub"), patch(
            "hermes.resolve_workspace_path", return_value="/ws"
        ) as mock_resolve:
            h._on_session_end(session_id="a")

        mock_resolve.assert_called_once_with("ws-default")
        manager.set_auto_checkpoint.assert_not_called()
        manager.advance_turn.assert_not_called()
        manager.create_checkpoint.assert_not_called()

    @pytest.mark.parametrize("with_rollback", [False, True])
    def test_skips_when_bare_workspace_lookup_fails(
        self, manager: MagicMock, capsys: pytest.CaptureFixture[str], with_rollback: bool
    ) -> None:
        manager.config.workspace = "ws-default"
        manager.take_rollback_workspaces.return_value = {"/ws"} if with_rollback else set()
        h._on_pre_llm_call(user_message="pending A", session_id="a")

        with patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws/sub"), patch(
            "hermes.resolve_workspace_path",
            side_effect=ValueError("daemon down"),
        ):
            h._on_session_end(session_id="a")

        out = capsys.readouterr().out
        assert "daemon down" in out
        assert "Automatic checkpoint skipped" in out
        assert "ws-ckpt-config view" in out
        manager.set_auto_checkpoint.assert_not_called()
        manager.advance_turn.assert_not_called()
        manager.create_checkpoint.assert_not_called()
        assert h._last_user_message == {}

    @pytest.mark.parametrize("exc", [ValueError("embedded null"), OSError("EACCES"), RuntimeError("loop")])
    def test_skips_when_cwd_check_raises_resolution_error(
        self, manager: MagicMock, capsys: pytest.CaptureFixture[str], exc: Exception
    ) -> None:
        with patch("hermes.cwd_inside_workspace", side_effect=exc):
            h._on_session_end(session_id="a")

        assert "Automatic checkpoint skipped" in capsys.readouterr().out
        manager.set_auto_checkpoint.assert_not_called()
        manager.advance_turn.assert_not_called()
        manager.create_checkpoint.assert_not_called()


@pytest.mark.parametrize("hook", [h._on_session_start, h._on_session_end])
def test_unknown_checkpoint_reports_requested_snapshot_id(
    hook: Callable[..., None], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manager = CheckpointManager(
        HermesPluginConfig(workspace=str(tmp_path), auto_checkpoint=True)
    )
    reply = json.dumps(
        {
            "schema": "ws-ckpt.checkpoint.v1",
            "status": "unknown",
            "created": None,
            "code": "IpcError",
            "message": "failed to read response length",
        }
    )
    with (
        patch("hermes.get_manager", return_value=manager),
        patch.object(manager, "init_workspace", return_value=CommandOutput(0, "", "")),
        patch.object(
            manager,
            "_run",
            side_effect=[
                CommandOutput(0, "ws-ckpt 0.8.0", ""),
                CommandOutput(1, reply, ""),
            ],
        ) as run,
    ):
        hook(session_id="test")

    version, checkpoint = [call.args[0] for call in run.call_args_list]
    assert version == ["--version"]
    assert checkpoint[0] == "checkpoint"
    requested_id = checkpoint[checkpoint.index("--snapshot") + 1]
    diagnostic = capsys.readouterr().out
    assert requested_id in diagnostic
    assert "unknown" in diagnostic and "saved" not in diagnostic
    assert "ws-ckpt list -w <workspace>" in diagnostic


@pytest.mark.parametrize("hook", [h._on_session_start, h._on_session_end])
def test_workspace_change_during_lookup_only_affects_next_hook(hook):
    manager = CheckpointManager(
        HermesPluginConfig(workspace="ws-default", auto_checkpoint=True)
    )
    commands = []

    def run(args):
        if args == ["--version"]:
            return CommandOutput(0, "ws-ckpt 0.8.1", "")
        commands.append((args[0], args[args.index("--workspace") + 1]))
        if args[0] == "checkpoint":
            return CommandOutput(0, _created_reply(args), "")
        if args[0] == "status":
            # A concurrent config update completes during the daemon lookup.
            manager.set_workspace("/next")
            return CommandOutput(0, '{"workspaces":[{"path":"/original"}]}', "")
        return CommandOutput(0, "", "")

    with (
        patch("hermes.checkpoint_manager._manager", manager),
        patch.object(manager, "_run", side_effect=run),
        patch("hermes.cwd_inside_workspace", return_value=(False, "/other")),
    ):
        hook(session_id="first")
        h._on_session_end(session_id="next")

    assert [ws for cmd, ws in commands if cmd == "checkpoint"] == ["ws-default", "/next"]


@pytest.mark.parametrize("hook", [h._on_session_start, h._on_session_end])
def test_workspace_lookup_failure_recovers_on_next_operation(hook, capsys):
    manager = CheckpointManager(
        HermesPluginConfig(workspace="ws-default", auto_checkpoint=True)
    )
    with (
        patch("hermes.get_manager", return_value=manager),
        patch(
            "hermes.resolve_workspace_path",
            side_effect=[ValueError("status unavailable"), "/ws"],
        ) as resolve,
        patch("hermes.cwd_inside_workspace", return_value=(False, "/other")),
        patch.object(
            manager, "init_workspace", return_value=CommandOutput(0, "", "")
        ),
        patch.object(manager, "create_checkpoint") as checkpoint,
    ):
        hook(session_id="first")
        checkpoint.assert_not_called()
        assert manager.config.auto_checkpoint is True
        assert manager.config.workspace == "ws-default"

        hook(session_id="next")
        assert resolve.call_count == 2
        checkpoint.assert_called_once()

    assert "status unavailable" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# _on_session_start
# ---------------------------------------------------------------------------


class TestOnSessionStart:
    @patch("hermes.get_manager")
    def test_skips_when_auto_disabled(self, mock_get_mgr):
        cfg = HermesPluginConfig(workspace="/ws", auto_checkpoint=False)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mock_get_mgr.return_value = mgr
        import hermes as h

        h._on_session_start()
        mgr.init_workspace.assert_not_called()

    @patch("hermes.get_manager")
    def test_skips_when_no_workspace(self, mock_get_mgr):
        cfg = HermesPluginConfig(workspace="", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mock_get_mgr.return_value = mgr
        import hermes as h

        h._on_session_start()
        mgr.set_auto_checkpoint.assert_not_called()

    @patch("hermes.CrontabManager.sync_with_retry")
    @patch("hermes.get_manager")
    def test_skips_when_whitespace_workspace(self, mock_get_mgr, mock_sync):
        cfg = HermesPluginConfig(
            workspace="   ", auto_checkpoint=True, cron_schedules=["0 * * * *"]
        )
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mock_get_mgr.return_value = mgr

        h._on_session_start()
        mock_sync.assert_not_called()
        mgr.set_auto_checkpoint.assert_not_called()
        mgr.init_workspace.assert_not_called()

    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws/sub")
    @patch("hermes.get_manager")
    def test_skips_when_cwd_inside_resolved_bare_workspace(self, mock_get_mgr, _):
        cfg = HermesPluginConfig(workspace="ws-default", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mock_get_mgr.return_value = mgr

        with patch("hermes.resolve_workspace_path", return_value="/ws") as mock_resolve:
            h._on_session_start()

        mock_resolve.assert_called_once_with("ws-default")
        mgr.set_auto_checkpoint.assert_not_called()
        mgr.init_workspace.assert_not_called()
        mgr.create_checkpoint.assert_not_called()

    def test_skips_when_bare_workspace_resolution_fails(
        self, capsys: pytest.CaptureFixture[str]
    ):
        cfg = HermesPluginConfig(workspace="ws-missing", auto_checkpoint=True)
        mgr = CheckpointManager(cfg)

        with patch("hermes.get_manager", return_value=mgr), patch(
            "hermes.resolve_workspace_path",
            side_effect=ValueError("status unavailable"),
        ), patch.object(mgr, "init_workspace") as mock_init, patch.object(
            mgr, "create_checkpoint"
        ) as mock_ckpt:
            h._on_session_start()

        out = capsys.readouterr().out
        assert "status unavailable" in out
        assert "Automatic checkpoint skipped" in out
        assert "ws-ckpt-config view" in out
        assert mgr.config.auto_checkpoint is True
        mock_init.assert_not_called()
        mock_ckpt.assert_not_called()

    @pytest.mark.parametrize("ws_value", ["/tmp/bad\x00ws", "  /tmp/bad\x00ws  "])
    @patch("hermes.CrontabManager.sync_with_retry")
    def test_skips_cron_and_snapshot_when_workspace_has_nul(
        self, mock_sync: MagicMock, ws_value: str
    ) -> None:
        cfg = HermesPluginConfig(
            workspace=ws_value, auto_checkpoint=True, cron_schedules=["0 * * * *"]
        )
        mgr = CheckpointManager(cfg)
        with patch("hermes.get_manager", return_value=mgr), patch.object(
            mgr, "init_workspace"
        ) as mock_init, patch.object(mgr, "create_checkpoint") as mock_ckpt:
            h._on_session_start()

        mock_sync.assert_not_called()
        assert mgr.config.auto_checkpoint is True
        mock_init.assert_not_called()
        mock_ckpt.assert_not_called()

    def test_sibling_prefix_directory_does_not_falsely_refuse(self) -> None:
        cfg = HermesPluginConfig(workspace="ws-default", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mgr.init_workspace.return_value = CommandOutput(
            exit_code=0, stdout="ok", stderr=""
        )
        mgr.create_checkpoint.return_value = CheckpointResult(
            success=True, message="ok", snapshot="s1"
        )

        with patch("hermes.get_manager", return_value=mgr), patch(
            "hermes.checkpoint_manager.os.getcwd", return_value="/ws-other"
        ), patch("hermes.resolve_workspace_path", return_value="/ws"):
            h._on_session_start()

        mgr.set_auto_checkpoint.assert_not_called()
        mgr.init_workspace.assert_called_once_with(workspace="/ws")
        mgr.create_checkpoint.assert_called_once()

    def test_proceeds_when_resolved_bare_workspace_outside_cwd(self):
        cfg = HermesPluginConfig(workspace="ws-default", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mgr.init_workspace.return_value = CommandOutput(
            exit_code=0, stdout="ok", stderr=""
        )
        mgr.create_checkpoint.return_value = CheckpointResult(
            success=True, message="ok", snapshot="s1"
        )

        with patch("hermes.get_manager", return_value=mgr), patch(
            "hermes.checkpoint_manager.os.getcwd", return_value="/other"
        ), patch("hermes.resolve_workspace_path", return_value="/ws") as mock_resolve:
            h._on_session_start()

        mock_resolve.assert_called_once_with("ws-default")
        mgr.set_auto_checkpoint.assert_not_called()
        mgr.init_workspace.assert_called_once_with(workspace="/ws")
        mgr.create_checkpoint.assert_called_once()

    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws/sub")
    @patch("hermes.get_manager")
    def test_skips_when_cwd_inside_workspace(self, mock_get_mgr, _):
        cfg = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mock_get_mgr.return_value = mgr
        import hermes as h

        h._on_session_start()
        mgr.set_auto_checkpoint.assert_not_called()

    @pytest.mark.parametrize("exc", [ValueError("embedded null"), OSError("EACCES"), RuntimeError("loop")])
    def test_skips_when_cwd_check_raises_resolution_error(
        self, exc: Exception, capsys: pytest.CaptureFixture[str]
    ):
        cfg = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)

        with patch("hermes.get_manager", return_value=mgr), patch(
            "hermes.cwd_inside_workspace", side_effect=exc
        ):
            h._on_session_start()

        assert "Automatic checkpoint skipped" in capsys.readouterr().out
        mgr.set_auto_checkpoint.assert_not_called()
        mgr.init_workspace.assert_not_called()
        mgr.create_checkpoint.assert_not_called()

    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/other")
    @patch("hermes.get_manager")
    def test_init_failure(self, mock_get_mgr, _):
        cfg = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mgr.init_workspace.return_value = CommandOutput(
            exit_code=1, stdout="", stderr="fail"
        )
        mock_get_mgr.return_value = mgr
        import hermes as h

        h._on_session_start()
        mgr.create_checkpoint.assert_not_called()

    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/other")
    @patch("hermes.get_manager")
    def test_success(self, mock_get_mgr, _):
        cfg = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mgr.init_workspace.return_value = CommandOutput(
            exit_code=0, stdout="ok", stderr=""
        )
        mgr.create_checkpoint.return_value = CheckpointResult(
            success=True, message="ok", snapshot="s1"
        )
        mock_get_mgr.return_value = mgr
        import hermes as h

        h._on_session_start()
        mgr.create_checkpoint.assert_called_once()

    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/other")
    @patch("hermes.get_manager")
    def test_second_session_keeps_baseline_after_already_initialized(
        self, mock_get_mgr, _
    ):
        cfg = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mgr.init_workspace.side_effect = [
            CommandOutput(exit_code=0, stdout="ok", stderr=""),
            CommandOutput(
                exit_code=1,
                stdout="",
                stderr="Error [AlreadyInitialized]: workspace is already registered: /ws",
            ),
        ]
        mgr.create_checkpoint.return_value = CheckpointResult(
            success=True, message="ok", snapshot="s1"
        )
        mock_get_mgr.return_value = mgr
        import hermes as h

        h._on_session_start()
        h._on_session_start()

        assert mgr.init_workspace.call_count == 2
        assert mgr.create_checkpoint.call_count == 2

    def test_already_initialized_requires_an_error_line_prefix(self):
        import hermes as h

        marker = "Error [AlreadyInitialized]:"
        assert h._init_already_registered(
            CommandOutput(
                exit_code=1,
                stdout="",
                stderr=f"\x1b[31m{marker} workspace is already registered\x1b[0m",
            )
        )
        assert not h._init_already_registered(
            CommandOutput(
                exit_code=1,
                stdout="",
                stderr=(
                    "Error [InternalError]: workspace registered but detached at "
                    f"'demo {marker} copy'; run ws-ckpt recover"
                ),
            )
        )
        assert not h._init_already_registered(
            CommandOutput(
                exit_code=1,
                stdout="",
                stderr=(
                    "Error [InternalError]: workspace registered but detached at "
                    f"'demo\u2028{marker} copy'; run ws-ckpt recover"
                ),
            )
        )

    def test_cron_lock_timeout_prints_lockdir_and_recovery(
        self, tmp_path, monkeypatch, capsys: pytest.CaptureFixture[str]
    ):
        import os
        import hermes.cron as cron_mod

        lock_dir = str(tmp_path / "ws-ckpt-cron-init.lockdir")
        os.mkdir(lock_dir, 0o700)
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", lock_dir)
        monkeypatch.setattr(cron_mod, "_LOCK_MAX_WAIT_S", 0.05)
        monkeypatch.setattr(cron_mod, "_LOCK_POLL_INTERVAL_S", 0.01)

        cfg = HermesPluginConfig(
            workspace="/ws", auto_checkpoint=False, cron_schedules=["0 * * * *"]
        )
        mgr = CheckpointManager(cfg)
        with (
            patch("hermes.get_manager", return_value=mgr),
            patch("hermes.cron._read_crontab") as mock_read,
        ):
            h._on_session_start()
            mock_read.assert_not_called()

        out = capsys.readouterr().out
        assert "[ws-ckpt] Cron sync failed due to cron lock failure:" in out
        assert "cron jobs may still be active" in out
        assert lock_dir in out
        assert "Timed out acquiring cron lock directory" in out
        assert "Confirm no live holder process is running" in out
        assert f"`rmdir {lock_dir}`" in out
        assert "after 3 attempts" not in out
        assert os.path.isdir(lock_dir)

    def test_cron_lock_os_error_prints_detail_and_recovery(
        self, tmp_path, monkeypatch, capsys: pytest.CaptureFixture[str]
    ):
        import errno
        import hermes.cron as cron_mod

        lock_dir = str(tmp_path / "ws-ckpt-cron-init.lockdir")
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", lock_dir)

        cfg = HermesPluginConfig(
            workspace="/ws", auto_checkpoint=False, cron_schedules=["0 * * * *"]
        )
        mgr = CheckpointManager(cfg)
        with (
            patch("hermes.get_manager", return_value=mgr),
            patch(
                "hermes.cron.os.mkdir",
                side_effect=PermissionError(errno.EACCES, "Permission denied"),
            ),
            patch("hermes.cron._read_crontab") as mock_read,
        ):
            h._on_session_start()
            mock_read.assert_not_called()

        out = capsys.readouterr().out
        assert "[ws-ckpt] Cron sync failed due to cron lock failure:" in out
        assert lock_dir in out
        assert "EACCES" in out
        assert f"`rmdir {lock_dir}`" in out
        assert "after 3 attempts" not in out

    def test_cron_command_failure_prints_generic_retry_message_without_lock_guidance(
        self, tmp_path, monkeypatch, capsys: pytest.CaptureFixture[str]
    ):
        import hermes.cron as cron_mod

        lock_dir = str(tmp_path / "ws-ckpt-cron-init.lockdir")
        monkeypatch.setattr(cron_mod, "_LOCK_PATH", lock_dir)

        cfg = HermesPluginConfig(
            workspace="/ws", auto_checkpoint=False, cron_schedules=["0 * * * *"]
        )
        mgr = CheckpointManager(cfg)
        with (
            patch("hermes.get_manager", return_value=mgr),
            patch("hermes.cron.shutil.which", return_value="/usr/bin/ws-ckpt"),
            patch("hermes.cron._read_crontab", return_value=None),
        ):
            h._on_session_start()

        out = capsys.readouterr().out
        assert "[ws-ckpt] Cron sync failed after 3 attempts" in out
        assert "cron jobs may still be active" in out
        assert lock_dir not in out
        assert "rmdir" not in out


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------


def _created_reply(args: list[str]) -> str:
    return json.dumps({
        "schema": "ws-ckpt.checkpoint.v1", "status": "succeeded",
        "created": True, "snapshot_id": args[args.index("--snapshot") + 1],
    })


class TestRegister:
    @patch("hermes.checkpoint_manager.subprocess.run")
    @patch("hermes.get_manager")
    def test_registered_hooks_pass_session_messages_to_cli(
        self, mock_get_mgr: MagicMock, mock_run: MagicMock
    ) -> None:
        mock_get_mgr.return_value = CheckpointManager(
            HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        )
        mock_run.side_effect = lambda argv, **kwargs: MagicMock(
            returncode=0, stderr="",
            stdout="ws-ckpt 0.8.0" if argv[1] == "--version" else _created_reply(argv),
        )
        ctx = MagicMock()
        h.register(ctx)
        hooks = {
            call.args[0]: call.args[1] for call in ctx.register_hook.call_args_list
        }

        hooks["pre_llm_call"](user_message="update config", session_id="a")
        hooks["pre_llm_call"](user_message="write report", session_id="b")
        hooks["on_session_end"](session_id="a")
        hooks["on_session_end"](session_id="b")
        hooks["on_session_end"](session_id="a")

        commands = [call.args[0] for call in mock_run.call_args_list]
        assert commands.pop(0) == ["ws-ckpt", "--version"]
        assert [argv[1] for argv in commands] == ["checkpoint"] * 3
        assert all("--json" in argv for argv in commands)
        assert [argv[argv.index("--message") + 1] for argv in commands] == [
            "update config",
            "write report",
            "agent turn",
        ]

    def test_registers_hooks_and_tools(self):
        import hermes as h

        ctx = MagicMock()
        h.register(ctx)
        assert ctx.register_hook.call_count == 3
        assert ctx.register_tool.call_count == 7
