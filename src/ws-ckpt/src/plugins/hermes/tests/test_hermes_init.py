"""Tests for hermes plugin __init__ module (hooks + register)."""

from collections.abc import Iterator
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
    def test_disables_when_no_workspace(self, mock_get_mgr):
        cfg = HermesPluginConfig(workspace="", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mock_get_mgr.return_value = mgr
        import hermes as h

        h._on_session_start()
        mgr.set_auto_checkpoint.assert_called_once_with(False)

    @patch("hermes.checkpoint_manager.os.getcwd", return_value="/ws/sub")
    @patch("hermes.get_manager")
    def test_disables_when_cwd_inside_workspace(self, mock_get_mgr, _):
        cfg = HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        mgr = MagicMock(spec=CheckpointManager)
        type(mgr).config = PropertyMock(return_value=cfg)
        mock_get_mgr.return_value = mgr
        import hermes as h

        h._on_session_start()
        mgr.set_auto_checkpoint.assert_called_once_with(False)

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


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------


class TestRegister:
    @patch("hermes.checkpoint_manager.subprocess.run")
    @patch("hermes.get_manager")
    def test_registered_hooks_pass_session_messages_to_cli(
        self, mock_get_mgr: MagicMock, mock_run: MagicMock
    ) -> None:
        mock_get_mgr.return_value = CheckpointManager(
            HermesPluginConfig(workspace="/ws", auto_checkpoint=True)
        )
        mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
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
        assert [argv[1] for argv in commands] == ["checkpoint"] * 3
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
